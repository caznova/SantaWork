# SantaWork สำหรับ Pi (`pi-mod`)

> 🌐 **ภาษา:** [English](../../../mods/pi-mod/README.md) | **ภาษาไทย**

Pi มี **สองบทบาทแยกกันอย่างชัดเจน** ใน SantaWork:

1. **Pi ในฐานะฮาร์เนสของ Boss (`mods/pi-mod` ตามคู่มือนี้)** เปลี่ยน CLI `pi` แบบโต้ตอบ (รวมถึงโหมด `pi --mode rpc`) ให้เป็นฮาร์เนส Boss ชั้นหนึ่งของ SantaWork เช่นเดียวกับ Claude Code, Antigravity, Codex และ ZCode รองรับนโยบาย Smart Boss, คำสั่ง `/santa-*` ครบ 14 คำสั่ง, Mission Control (`http://127.0.0.1:19898`), บริการกลาง Built-in บน CPU (Worker-Memory, Knowledge Gate, Skill-Resolver, Code-Index) และ Agent Mail ข้ามเครื่องผ่าน **SantaWork Network (`#/network`)**
2. **Pi ในฐานะแบ็กเอนด์ CLI ของเวิร์กเกอร์ swarm (`engine_policy.default_cli: "pi"`)** สำหรับ Custom Providers นั้น SantaWork รองรับแบ็กเอนด์ CLI เวิร์กเกอร์เฉพาะ **`pi`** และ **`maki`** เท่านั้น (ค่าเริ่มต้นคือ `maki`, ตั้งค่าพาธไบนารี `Pi` และ `Maki` ใน `engine_policy.cli_paths` ได้ที่หน้า **Models → Pool `#/pool`** และตั้งค่าผู้ให้บริการ/พร็อกซีใน `#/providers` และ `#/proxies`) เมื่อเลือก `pi` ตัวรัน DAG จะเรียกเวิร์กเกอร์ `pi` แบบไม่มีหน้าจอพร้อม `models.json` เฉพาะงาน, MCP ตามขอบเขต และ `piWorkerExtension.js` ดูรายละเอียดส่วนนี้ได้ใน[คู่มือแบ็กเอนด์](../backends.md)

บิลด์ Core จากรากรีโปก่อด้วย `npm --prefix mods/claude-mod run build` กฎที่สร้างขึ้นมี `verificationDiscipline` จาก `templates/boss-policy.json` (ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย) และตอบกลับตาม `response_language` ใน `config/santawork.json` (ตั้งค่าได้ใน **Settings `#/settings`**, ค่าเริ่มต้นคือ **`English`**)

## การตั้งค่าการเชื่อมต่อ (`mod-connection.json`)

`pi-mod` อ่านไฟล์ `<mod>/config/mod-connection.json` / `santawork.config.json` (หรือค่าที่ตั้งทับใน `~/.santawork/mods/pi-mod.json`, `~/.santawork/mod-connection.json` หรือ `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) เพื่อเชื่อมต่อไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898`), LAN IP หรือ URL สาธารณะผ่าน Tailscale Funnel / Cloudflare Tunnel คัดลอก URL เชื่อมต่อได้ในคลิกเดียวจาก **Settings (`#/settings`)** หรือแถบเครื่องมือแอป macOS หรือส่ง `--url <url> --token <tok>` ให้ `install-plugin.sh`

## ส่วนประกอบและลำดับเหตุการณ์

การทำงานทั้งหมดด้านล่างอยู่ในส่วนขยาย Pi ที่ [`extensions/santaclaude/index.js`](../../../mods/pi-mod/extensions/santaclaude/index.js) (`module.exports = function santaPiExtension(pi)`):

- **คำสั่ง `/santa-*` 14 คำสั่งและทักษะ `/skill:santa-*`** ส่วนขยายใช้ `pi.registerCommand` ลงทะเบียน `santa-<cmd>` ครบทั้ง 14 รายการ (`cancel`, `diff`, `forget`, `goal`, `index`, `msg`, `pool`, `remember`, `review`, `rotate`, `run`, `status`, `sync`, `ui`) โดยแต่ละคำสั่งจะส่งต่อไปยัง `/skill:santa-<cmd>` ที่ตรงกันผ่าน `pi.sendUserMessage` (ใช้ `deliverAs: 'followUp'` หากรอบเดิมยังทำงานอยู่) เนื้อหาทักษะมาจาก `skills/santa-<cmd>/SKILL.md` ที่สร้างจาก `templates/`
- **`config/mod-connection.json` / [`santawork.config.json`](../../../mods/pi-mod/santawork.config.json)** — ค่าเริ่มต้นสำหรับการเชื่อมต่อ Mission Control (`http://127.0.0.1:19898`)
- **[`AGENTS.md`](../../../mods/pi-mod/AGENTS.md)** — ไฟล์กฎที่รวมนโยบาย Smart Boss และดัชนีคำสั่ง ติดตั้งไว้ระหว่าง `SANTACLAUDE:START` / `SANTACLAUDE:END` ใน `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/AGENTS.md` และส่วนขยายจะต่อท้ายนโยบายเข้ากับพรอมต์ระบบเมื่อเปิดใช้งานและยังไม่มีเครื่องหมายนโยบายอยู่ในพรอมต์
- **เหตุการณ์ Pi ทั้ง 6 ประเภท:**
  - `session_start` — ตั้ง `PI_SESSION_ID`/`CLAUDE_CODE_SESSION_ID`, ปลุก Mission Control (`dashboard/server.py` บน `:19898`) หากเชื่อมในเครื่องและยังไม่ได้รัน, ลงทะเบียนโฟลเดอร์โปรเจกต์กับตัวเฝ้าดู Code-Index บน CPU ในโปรเซส (`scripts/ensure-project-watcher.py` — ไม่ใช้ `launchd` `.plist`, ยกเว้นเมื่อตั้ง `SANTA_NO_SPAWN_DAEMONS=1`), ลงทะเบียนเซสชัน และแสดงแถบสถานะผ่าน `ctx.ui.setStatus` เมื่อมี UI ทั้งนี้ Central Skills เริ่มต้นแบบสะอาด (`0` ทักษะ, `0` สถิติการฉีด) โดยไม่มีการดันทักษะจากเครื่องโฮสต์ขึ้นไปเบื้องหลังโดยอัตโนมัติ การซิงก์ทักษะต้องสั่งเองผ่าน `/santa-sync` หรือหน้า **Brain → Skills (`#/skills`)** (ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills**)
  - `input` — ส่งหลักฐานว่าผู้ใช้พิมพ์ `/santa-remember` เองให้ Knowledge Gate (`human_typed`) แล้วคืน `{ action: 'continue' }` เสมอ
  - `before_agent_start` — เขียนเหตุการณ์พรอมต์ลง `~/.santawork/agent-bus/spool.jsonl`, รับ Agent Mail, เพิ่ม `[SantaClaude Project Paths: plans_dir=...; santa_cli=...]` ในรอบแรกของโปรเจกต์, รวบรวมสถานะ Git นโยบายความจำ ทักษะ JIT และข้อมูลจาก Worker-Memory (จำกัดเวลา 4.5 วินาที) และต่อท้ายนโยบาย Smart Boss ใน `event.systemPrompt` หากยังไม่มี
  - `tool_call` — แทรก `CLAUDE_CODE_SESSION_ID` ในคำสั่ง `bash` ที่เรียก SantaWork CLI, ส่งเหตุการณ์ `PreToolUse` ที่ปกปิดข้อมูลลับแล้วไปยัง Mission Control และตรวจข้อจำกัดการกระจายงานด้านล่าง
  - `tool_execution_end` — ส่งเหตุการณ์ `PostToolUse` และหลักฐานการรัน bash ให้ Knowledge Gate
  - `agent_settled` — เมื่อเอเจนต์จบรอบ จะซิงก์เฉพาะทักษะใน `~/.santawork/skills/own` และ `SANTAWORK_SKILL_SOURCES` ที่ระบุไว้ และบันทึก `Stop` รุ่น v2 ผ่าน [`hook-spool.sh`](../../../mods/claude-mod/hooks/hook-spool.sh)
- **ข้อจำกัดการกระจายงานของ Smart Boss** — ในเซสชัน Boss ของโปรเจกต์ `tool_call` จะบล็อก **`subagent`, `Agent`, `Task`, `Workflow`, `spawn_agent`** พร้อมแนะนำให้ส่งแผน DAG ของ SantaWork ผ่าน `/santa-run` (กระจายงานผ่านพูล `fast` และ `pinned`) ยกเว้นเซสชันอิสระนอก `~/projects`, กรณีมีไฟล์ `~/.santawork/boss-mode-off` และเวิร์กเกอร์ swarm (เมื่อมี `SANTA_SWARM=1` ส่วนขยายจะจบการทำงานตั้งแต่ต้น)
- **`ctx.ui.setStatus` รองรับ RPC** — ตรวจ `ctx?.hasUI` ก่อนส่งคำขอ RPC `setStatus` (`statusKey: 'santaclaude'`) ทำให้ไคลเอนต์โหมด RPC แสดงแถบสถานะเดียวกับ UI ในเทอร์มินัล

เมื่อตั้ง `SANTA_DASHBOARD_CHAT=1` ตอนเริ่มจะลงทะเบียนเซสชันเท่านั้น โดยไม่ปลุกโปรเซสเบื้องหลัง ไม่ซิงก์ทักษะ และไม่แสดงป้ายสถานะ ส่วน `agent_settled` จะข้ามทั้งการซิงก์และบันทึก `Stop`

## สิ่งที่ต้องเตรียม

- เช็กเอาต์ SantaWork (`SANTAWORK_ROOT`) ที่ **บิลด์ `mods/claude-mod/dist` แล้ว** (เปลี่ยนตำแหน่งได้ด้วย `SANTA_CLAUDE_MOD_DIST`)
- ติดตั้ง `pi` เรียบร้อยแล้ว (`PI_CODING_AGENT_DIR` ใช้เลือกไดเรกทอรีเอเจนต์ ค่าเริ่มต้นคือ `~/.pi/agent`)

## ติดตั้ง

จากรากรีโป:

```sh
./mods/pi-mod/scripts/install-plugin.sh
# กรณีต้องการระบุเซิร์ฟเวอร์ LAN หรือ Tunnel:
# ./mods/pi-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

ตัวติดตั้งสร้าง symlink ของ `extensions/santaclaude/` และโฟลเดอร์ `skills/santa-*` ทั้ง 14 รายการลงใน `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` โดยไม่เขียนทับไดเรกทอรีจริง (สร้างลิงก์เตรียมไว้แล้วสลับแบบอะตอมมิก) และอัปเดตเฉพาะบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` ใน `AGENTS.md` โดยไม่แตะการตั้งค่าโมเดลหรือผู้ให้บริการของคุณ เริ่ม `pi` ใหม่แล้วพิมพ์ `/santa-status` เพื่อดูสถานะ Mission Control หรือ `/santa-run` เพื่อส่งแผนงาน เก็บเช็กเอาต์ไว้ที่เดิม และรันตัวติดตั้งซ้ำเมื่อย้ายพาธหรืออัปเดตกฎ

## โหมด Pi RPC (`pi --mode rpc`)

ไคลเอนต์ที่ใช้ `pi --mode rpc` สามารถใช้ชุดติดตั้งเดียวกันได้เลย เพียงรีสตาร์ตโปรเซส Pi เพื่อโหลดคำสั่ง รายการ `/santa-*` จะปรากฏใน RPC `get_commands` คู่กับ `/skill:santa-*` และสถานะเซสชันจะส่งผ่าน `setStatus` ที่รองรับ RPC โดยไม่ต้องลงปลั๊กอินแยก

## สร้างใหม่และตรวจสอบ

แก้ไขที่ `templates/` เท่านั้น ไม่แก้ไฟล์ Markdown ที่สร้างแล้ว จากรากรีโปให้รัน:

```sh
node scripts/render-harness.cjs --harness pi --out mods/pi-mod
node scripts/render-harness.cjs --harness pi --out mods/pi-mod --check
```

## ทดสอบ

```sh
node ./mods/pi-mod/test/test_adapter.cjs
```

ชุดทดสอบขับเคลื่อนส่วนขยายจริงร่วมกับ API `pi` จำลอง, `SANTAWORK_HOME` ชั่วคราว และ Core ที่คอมไพล์จริง ครอบคลุมทั้งคำสั่ง, เหตุการณ์ทั้ง 6 รายการ, Agent Mail, ข้อจำกัดการกระจายงาน และรูปแบบ RPC `setStatus`/`get_commands` ของ `pi --mode rpc`

## ถอนการติดตั้ง

ลบ symlink `extensions/santaclaude` และ `skills/santa-*` ออกจาก `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` และลบบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` ออกจาก `AGENTS.md` ในไดเรกทอรีนั้น

## เอกสารที่เกี่ยวข้อง

[รวมม็อด](../mods.md) · [ภาพรวมระบบ](../../../README.th.md) · [โหมดและพูล](../modes.md) · [แบ็กเอนด์](../backends.md)
