# SantaWork — ตัวเชื่อม Antigravity (`antigravity-mod`)

> 🌐 **ภาษา:** [English](../../../mods/antigravity-mod/README.md) | **ภาษาไทย**

ปลั๊กอินเนทีฟสำหรับ Google Antigravity เชื่อมเซสชัน Antigravity เข้ากับ SantaWork Core (`mods/claude-mod` — Mission Control บน `http://127.0.0.1:19898`, ระบบกระจายงานแบบ DAG, Worker-Memory ที่ผ่านการคัดกรอง, Central Skill-Resolver, Code-Index และ Agent Mail) **โดยไม่แก้ไขไฟล์ Core แม้แต่ไฟล์เดียว**

บิลด์ Core จากรากรีโปก่อด้วย `npm --prefix mods/claude-mod run build` กฎที่สร้างขึ้นมี `verificationDiscipline` จาก `templates/boss-policy.json` (ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย) และใช้ภาษาตอบกลับตาม `response_language` ใน `config/santawork.json` (ตั้งค่าได้ใน **Settings `#/settings`**, ค่าเริ่มต้นคือ **`English`**)

## การตั้งค่าการเชื่อมต่อ (`mod-connection.json`)

`antigravity-mod` อ่านไฟล์ `<mod>/config/mod-connection.json` / `santawork.config.json` (รวมถึงค่าที่ผู้ใช้ตั้งทับใน `~/.santawork/mods/antigravity-mod.json`, `~/.santawork/mod-connection.json` หรือ `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) เพื่อเชื่อมต่อไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898`), LAN IP หรือ URL สาธารณะผ่าน Tailscale Funnel / Cloudflare Tunnel สามารถคัดลอก URL เชื่อมต่อได้ในคลิกเดียวจาก **Settings (`#/settings`)** หรือแถบเครื่องมือแอป macOS หรือส่ง `--url <url> --token <tok>` ให้ `install-plugin.sh`

## ส่วนประกอบ

- **[`plugin.json`](../../../mods/antigravity-mod/plugin.json)** — ไฟล์กำกับปลั๊กอิน `santaclaude` ของ Antigravity
- **`config/mod-connection.json` / [`santawork.config.json`](../../../mods/antigravity-mod/santawork.config.json)** — ค่าเริ่มต้นสำหรับการเชื่อมต่อ Mission Control (`http://127.0.0.1:19898`)
- **[`hooks.json`](../../../mods/antigravity-mod/hooks.json) และ [`hooks/adapter.cjs`](../../../mods/antigravity-mod/hooks/adapter.cjs)** — ตัวแปลงข้อมูลแบบ camelCase ทาง stdin/stdout สำหรับฮุกทั้ง 5 เหตุการณ์:
  - `SessionStart`: ปลุก Mission Control (`:19898` หรือ URL ที่กำหนด), ลงทะเบียนโฟลเดอร์โปรเจกต์กับตัวเฝ้าดู Code-Index บน CPU ที่รันในโปรเซสเดียวกับ SantaWork ผ่าน `scripts/ensure-project-watcher.py` (ไม่ใช้ `launchd` `.plist`) และลงทะเบียนเซสชัน ทั้งนี้ Central Skills เริ่มต้นแบบสะอาด (`0` ทักษะ, `0` สถิติการฉีด) โดยไม่มีการดันทักษะจากเครื่องโฮสต์ขึ้นไปเบื้องหลังโดยอัตโนมัติ
  - `PreInvocation`: ตั้ง `ANTIGRAVITY_CONVERSATION_ID`, เรียก Core ด้วย `harness: 'agy'` หนึ่งครั้งต่อรอบข้อความของผู้ใช้, รับ Agent Mail และบันทึกคำขอให้จดจำที่ผู้ใช้พิมพ์เอง รอบแรกในโปรเจกต์จะสร้างไดเรกทอรีแผนงานและแจ้ง `plans_dir` กับ `santa_cli` ในบรรทัดเดียว โดยไม่ส่งนโยบายซ้ำเพราะ Antigravity โหลดจาก [`rules/AGENTS.md`](../../../mods/antigravity-mod/rules/AGENTS.md) อยู่แล้ว
  - `PreToolUse`: ตรวจข้อจำกัดการกระจายงานของ Smart Boss ตามรายละเอียดด้านล่าง โดยยังอนุญาตให้แก้ไฟล์ รันคำสั่ง และเรียกเอเจนต์ย่อยเฉพาะทางได้ตามปกติ พร้อมแนบ `CLAUDE_CODE_SESSION_ID` เป็นค่าสำรองเมื่อรัน CLI ผ่านเชลล์
  - `PostToolUse`: ส่งอาร์กิวเมนต์ของ `run_command` และผลลัพธ์จากบันทึกการสนทนา (รวมถึงอ่าน `transcript_full.jsonl` เมื่อข้อความถูกตัดทอน) ไปให้ Core รับรองผล โดยรายงานเหตุการณ์ทั้งก่อนและหลังใช้เครื่องมือแบบอะซิงโครนัส
  - `Stop`: ปิดรอบปัจจุบันเพื่อเตรียมรับ `PreInvocation` รอบถัดไป, ซิงก์เฉพาะทักษะใน `~/.santawork/skills/own` และ `SANTAWORK_SKILL_SOURCES` ที่เปิดใช้ไว้ (ไม่ดันทักษะของฮาร์เนสขึ้นเอง) และบันทึกเหตุการณ์รุ่น v2 ลง `~/.santawork/agent-bus/spool.jsonl` ผ่าน [`hook-spool.sh`](../../../mods/claude-mod/hooks/hook-spool.sh)
  - **`SANTA_SWARM=1`**: ตัวเชื่อมกำหนดบทบาทเป็น `swarm` สำหรับเวิร์กเกอร์ `agy` แบบไม่มีหน้าจอที่ `dagRunner` เรียกใช้
- Core แปลงชื่อเครื่องมือของ Antigravity สำหรับทักษะที่ฉีดตามงาน (JIT) จาก `templates/harnesses.json` ก่อนประกอบพรอมต์
- **`skills/santa-*/SKILL.md` (ทักษะ 14 รายการ คำนำหน้า `/santa-*`)**:
  `santa-cancel`, `santa-diff`, `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`, `santa-pool`, `santa-remember`, `santa-review`, `santa-rotate`, `santa-run`, `santa-status`, `santa-sync`, `santa-ui` (รองรับ `run_command` แบบเบื้องหลังร่วมกับ Reactive Wakeup สำหรับ `wait <pipelineId>`) การซิงก์ทักษะขึ้น Central Skills เป็นแบบเลือกสั่งเองเท่านั้นผ่าน `/santa-sync` หรือหน้า **Brain → Skills (`#/skills`)** (ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills**)
- **[`rules/AGENTS.md`](../../../mods/antigravity-mod/rules/AGENTS.md)** — นโยบาย Smart Boss และดัชนีคำสั่ง สร้างจาก `templates/` ห้ามแก้ไขไฟล์นี้โดยตรง
- **[`sidecars/mission_control/`](../../../mods/antigravity-mod/sidecars/mission_control/sidecar.json)** — ส่วนขยาย UI ใน Auxiliary Pane ขับเคลื่อนด้วย `sidecar_sdk` แสดงแถบสถานะ `👑 Boss` / `🐝 swarm` แบบสด (จากไฟล์ที่สร้างอัตโนมัติ [`roleBandState.mjs`](../../../mods/antigravity-mod/sidecars/mission_control/roleBandState.mjs)) คู่กับแดชบอร์ด SantaWork Mission Control (`http://127.0.0.1:19898`)
- **[`test/test_adapter.cjs`](../../../mods/antigravity-mod/test/test_adapter.cjs)** — ชุดทดสอบสัญญาข้อมูลและฮุกแบบแยกอิสระ ตรวจสอบทุกฮุก โมดูล sidecar และทักษะโดยไม่แตะ Core

## ข้อจำกัดของ Smart Boss

ในเซสชันที่ Boss ทำงานในโปรเจกต์ `PreToolUse` จะปฏิเสธเครื่องมือกระจายงานเนทีฟของฮาร์เนส:

- **บล็อก:** `swarm`, `run_workflow` และ `invoke_subagent` ที่ระบุ `TypeName: self` บน `Workspace: branch` หรือ `Workspace: share`
- **ยกเว้น:** เซสชันอิสระนอก `~/projects`, เวิร์กเกอร์ swarm (`SANTA_SWARM=1`), บทบาทอื่นที่ไม่ใช่ Boss และกรณีที่มีไฟล์ `~/.santawork/boss-mode-off`

ข้อความปฏิเสธจะแนะนำให้โมเดลเขียนแผน DAG ของ SantaWork แล้วสั่งรันด้วย `/santa-run` แทน (กระจายงานผ่านพูล `fast` และ `pinned` ด้วยฮาร์เนส `pi`/`maki` หรือ CLI แบบ Subscription `agy`/`muse`/`claude`) หากฮุกเครื่องมือถูกเรียกก่อนบิลด์ Core ตัวเชื่อมจะไม่ส่งข้อมูลดิบของเครื่องมือออกไป

## สร้างกฎและทักษะใหม่

แก้ไขที่ `templates/` เท่านั้น ไม่แก้ไฟล์ Markdown ที่สร้างแล้ว จากรากรีโปให้รัน:

```sh
node scripts/render-harness.cjs --harness agy --out mods/antigravity-mod
node scripts/render-harness.cjs --harness agy --out mods/antigravity-mod --check
```

คำสั่ง `--check` เปรียบเทียบไฟล์ที่สร้างทุกไบต์โดยอนุญาตให้ไฟล์รันไทม์ของปลั๊กอินอยู่ร่วมกันได้ ตัวเชื่อมนี้ต้องใช้ Core ที่คอมไพล์แล้ว (`mods/claude-mod/dist`) สำหรับนโยบาย `santa-*`, การรับรอง `run_command`, การจองรอบแรก และการรับ/ยืนยัน Agent Mail

## ติดตั้งและตรวจสอบ

```sh
sh ./mods/antigravity-mod/scripts/install-plugin.sh
# กรณีต้องการระบุเซิร์ฟเวอร์ LAN หรือ Tunnel:
# sh ./mods/antigravity-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
node ./mods/antigravity-mod/test/test_adapter.cjs
```

ตัวติดตั้งสร้าง symlink จาก `${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/santaclaude` มายังไดเรกทอรีนี้โดยไม่เขียนทับไดเรกทอรีจริง เก็บเช็กเอาต์ที่บิลด์แล้วไว้ในพาธถาวร (กำหนด `SANTAWORK_ROOT` ได้หากต้องการเปลี่ยนพาธ) ชุดทดสอบใช้ `SANTAWORK_HOME` ชั่วคราว บริการจำลองในเครื่อง และ Core ที่คอมไพล์จริง

## ถอนการติดตั้ง

ลบเฉพาะ symlink ที่ตัวติดตั้งสร้างไว้:

```sh
rm "${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/santaclaude"
```

## เอกสารที่เกี่ยวข้อง

[รวมม็อด](../mods.md) · [ภาพรวมระบบ](../../../README.th.md) · [โหมดและพูล](../modes.md) · [แบ็กเอนด์](../backends.md)
