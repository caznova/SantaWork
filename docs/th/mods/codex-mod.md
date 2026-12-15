# SantaWork สำหรับ Codex (`codex-mod`)

> 🌐 **ภาษา:** [English](../../../mods/codex-mod/README.md) | **ภาษาไทย**

ปลั๊กอินเนทีฟนี้เชื่อม Codex CLI เข้ากับ SantaWork Mission Control (`http://127.0.0.1:19898`) มาพร้อมทักษะ `$santa-*` ครบ 14 รายการ, นโยบาย Smart Boss ที่สร้างจากแม่แบบกลาง, การตั้งค่าการเชื่อมต่อ และฮุกตามเหตุการณ์ 5 รายการ โดยเรียกใช้ SantaWork Core ที่คอมไพล์แล้ว (`mods/claude-mod/dist`) และเชื่อมกับบริการกลาง Built-in บน CPU ของ SantaWork (Worker-Memory, Knowledge Gate, Skill-Resolver และ Code-Index) โดยไม่ต้องติดตั้งบริการแยกหรือสร้าง `launchd` `.plist`

บิลด์ Core จากรากรีโปก่อด้วย `npm --prefix mods/claude-mod run build` กฎที่สร้างขึ้นมี `verificationDiscipline` จาก `templates/boss-policy.json` (ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย) และตอบกลับผู้ใช้ตาม `response_language` ใน `config/santawork.json` (ตั้งค่าได้ใน **Settings `#/settings`**, ค่าเริ่มต้นคือ **`English`**)

## การตั้งค่าการเชื่อมต่อ (`mod-connection.json`)

`codex-mod` อ่านไฟล์ `<mod>/config/mod-connection.json` / `santawork.config.json` (หรือค่าที่ตั้งทับใน `~/.santawork/mods/codex-mod.json`, `~/.santawork/mod-connection.json` หรือ `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) เพื่อเชื่อมต่อไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898`), LAN IP หรือ URL สาธารณะผ่าน Tailscale Funnel / Cloudflare Tunnel สามารถคัดลอก URL เชื่อมต่อได้ในคลิกเดียวจาก **Settings (`#/settings`)** หรือแถบเครื่องมือแอป macOS หรือส่ง `--url <url> --token <tok>` ให้ `install-plugin.sh`

## ส่วนประกอบ

- **[`.codex-plugin/plugin.json`](../../../mods/codex-mod/.codex-plugin/plugin.json)** — ไฟล์กำกับปลั๊กอินเนทีฟของ Codex (`santaclaude`, `skills: ./skills/`, `requires_local_executor`)
- **`config/mod-connection.json` / [`santawork.config.json`](../../../mods/codex-mod/santawork.config.json)** — ค่าเริ่มต้นสำหรับการเชื่อมต่อ Mission Control (`http://127.0.0.1:19898`)
- **[`.claude-plugin/marketplace.json`](../../../mods/codex-mod/.claude-plugin/marketplace.json) และ [`.agents/plugins/marketplace.json`](../../../mods/codex-mod/.agents/plugins/marketplace.json)** — มาร์เก็ตเพลซในเครื่อง (`santaclaude-codex`) เพื่อให้ลงทะเบียนปลั๊กอินด้วย `codex plugin add santaclaude@santaclaude-codex` ได้
- **[`AGENTS.md`](../../../mods/codex-mod/AGENTS.md)** — ไฟล์กฎที่สร้างจากนโยบาย Smart Boss และดัชนีคำสั่ง ตัวติดตั้งจะนำไปวางระหว่างเครื่องหมาย `<!-- SANTACLAUDE:START -->` และ `<!-- SANTACLAUDE:END -->` ใน `$CODEX_HOME/AGENTS.md`
- **[`hooks/hooks.template.json`](../../../mods/codex-mod/hooks/hooks.template.json) และ [`hooks/adapter.cjs`](../../../mods/codex-mod/hooks/adapter.cjs)** — ฮุก 5 เหตุการณ์ (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) โดยแทนที่ `__CODEX_MOD_ROOT__` ด้วยพาธเต็มของม็อดขณะติดตั้ง
- **`skills/santa-*/SKILL.md` (ทักษะ `$santa-*` 14 รายการ)**: `santa-cancel`, `santa-diff`, `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`, `santa-pool`, `santa-remember`, `santa-review`, `santa-rotate`, `santa-run`, `santa-status`, `santa-sync`, `santa-ui`
- **[`test/test_adapter.cjs`](../../../mods/codex-mod/test/test_adapter.cjs)** — ชุดทดสอบตัวเชื่อมแบบแยกอิสระ ใช้ `SANTAWORK_HOME` ชั่วคราว บริการจำลองในเครื่อง และ Core ที่คอมไพล์จริง

## ข้อจำกัดของ Smart Boss

เมื่อ Boss ทำงานในโปรเจกต์ `PreToolUse` จะปฏิเสธการกระจายงานด้วย **`spawn_agent`, `Agent`, `Task` และ `Workflow`** แล้วแนะนำให้ส่งแผน DAG ของ SantaWork ด้วย `$santa-run` แทน (กระจายงานผ่านพูล `fast` และ `pinned` ด้วยฮาร์เนส `pi`/`maki` หรือ CLI แบบ Subscription `agy`/`muse`/`claude`) ข้อจำกัดนี้ไม่ใช้กับเซสชันอิสระ, เวิร์กเกอร์ swarm (`SANTA_SWARM=1`) หรือเมื่อมีไฟล์ `~/.santawork/boss-mode-off` ทั้งนี้ Boss ยังแก้ไขไฟล์และใช้เชลล์ได้โดยตรงตามปกติ

## การทำงานของตัวติดตั้ง

เมื่อเรียก `./mods/codex-mod/scripts/install-plugin.sh` จากเช็กเอาต์ SantaWork ที่บิลด์ `mods/claude-mod/dist/index.js` แล้ว ตัวติดตั้งจะทำงานดังนี้:

- รองรับตัวเลือก `--url <url> --token <tok>` เพื่อบันทึกค่าการเชื่อมต่อลง `~/.santawork/mods/codex-mod.json`
- ทำงานกับ `${CODEX_HOME:-$HOME/.codex}` (หากใช้โปรไฟล์แยกให้ export `CODEX_HOME` ก่อน)
- **รวมฮุกเข้า `hooks.json` แบบอะตอมมิก**: แทนที่คำสั่งฮุกเดิมทั้งพาธเก่า `/codex-mod/hooks/adapter.cjs` และพาธปัจจุบัน `/mods/codex-mod/hooks/adapter.cjs` ทำให้ติดตั้งซ้ำได้โดยฮุกไม่ซ้ำและไม่กระทบฮุกของเครื่องมืออื่น
- **`AGENTS.md`**: เพิ่มหรืออัปเดตเฉพาะบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` โดยคงเนื้อหาส่วนอื่นของคุณไว้ครบถ้วน (หากเครื่องหมายเปิด-ปิดไม่สมดุลจะยกเลิกโดยไม่แก้ไฟล์)
- **ลิงก์ทักษะ**: สร้าง symlink ของทักษะ `santa-*` ทั้ง 14 รายการลงใน `$CODEX_HOME/skills/` โดยไม่เขียนทับไดเรกทอรีทักษะจริง
- **ลงทะเบียนมาร์เก็ตเพลซ**: เรียก `codex plugin marketplace add` และ `codex plugin add santaclaude@santaclaude-codex` แบบ best-effort (หากออฟไลน์สามารถตั้ง `SANTA_SKIP_CLI_INSTALL=1` เพื่อข้ามขั้นตอนนี้ได้)

เก็บเช็กเอาต์ไว้ในพาธถาวรเนื่องจากฮุกและทักษะอ้างอิงพาธโดยตรง หาก Core ที่บิลด์ไว้อยู่คนละเช็กเอาต์ ให้ตั้ง `SANTAWORK_ROOT` ในสภาพแวดล้อมของ Codex โปรเซสฮุกต้องเรียกใช้ Node และ Python 3 ได้ หลังติดตั้งให้เริ่ม Codex ใหม่และตรวจสอบการอนุญาตฮุกก่อนเรียก `$santa-status`

## สิ่งที่จะเกิดขึ้นเมื่อใช้งาน

- **เริ่มเซสชัน (`SessionStart`)**: ตรวจสอบ Mission Control ที่ `http://127.0.0.1:19898` (หรือ URL ที่ตั้งค่าไว้) เซสชัน Boss จะลงทะเบียนกับ Mission Control และลงทะเบียนโฟลเดอร์โปรเจกต์กับตัวเฝ้าดู Code-Index บน CPU ในโปรเซส (`scripts/ensure-project-watcher.py` ไม่ใช้ `launchd` `.plist`) ส่วน Central Skills เริ่มต้นแบบสะอาด (`0` ทักษะ, `0` สถิติการฉีด) โดยไม่ดันทักษะจากโฮสต์ขึ้นไปเอง การซิงก์ทักษะเป็นแบบเลือกสั่งเองผ่าน `$santa-sync` หรือหน้า **Brain → Skills (`#/skills`)** (ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills**)
- **ส่งพรอมต์ (`UserPromptSubmit`)**: รับ Agent Mail (ทั้งในเครื่องและข้ามเครื่องผ่าน **SantaWork Network `#/network`**) พร้อมโหลดบริบทเฉพาะ Codex จาก Core รอบปกติครั้งแรกในโปรเจกต์จะแนบพาธแผนงานและ CLI ที่ตรวจพบ ส่วนตัวนโยบายอยู่ใน `AGENTS.md`
- **ใช้เครื่องมือ (`PreToolUse` / `PostToolUse`)**: ส่งข้อมูลเหตุการณ์ไปยัง Mission Control และส่งหลักฐานให้ Knowledge Gate โดย Boss แก้ไฟล์และรันเชลล์ได้ตามปกติ แต่การกระจายงานหลายเอเจนต์ให้ใช้ `$santa-run` แทน
- **จบรอบ (`Stop`)**: บันทึกเหตุการณ์รุ่น v2 ลง `~/.santawork/agent-bus/spool.jsonl` ผ่าน `hook-spool.sh` (รอไม่เกิน 2 วินาที) และซิงก์เฉพาะทักษะใน `~/.santawork/skills/own` และ `SANTAWORK_SKILL_SOURCES` ที่ระบุไว้

## ติดตั้ง

```sh
./mods/codex-mod/scripts/install-plugin.sh
# กรณีต้องการระบุเซิร์ฟเวอร์ LAN หรือ Tunnel:
# ./mods/codex-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

## สร้างใหม่และตรวจสอบ

แก้ไขที่ `templates/` เท่านั้น ไม่แก้ไฟล์ Markdown ที่สร้างแล้ว จากรากรีโปให้รัน:

```sh
node scripts/render-harness.cjs --harness codex --out mods/codex-mod
node scripts/render-harness.cjs --harness codex --out mods/codex-mod --check
```

## ทดสอบ

จากรากรีโป:

```sh
node ./mods/codex-mod/test/test_adapter.cjs
```

## ถอนการติดตั้ง

ลบคำสั่งฮุกของ SantaWork ทั้ง 5 รายการออกจาก `$CODEX_HOME/hooks.json`, ลบบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` ออกจาก `$CODEX_HOME/AGENTS.md` และลบ symlink `santa-*` ทั้ง 14 รายการออกจาก `$CODEX_HOME/skills/` หากลงทะเบียนปลั๊กอินไว้ให้รันเพิ่มเติม:

```sh
codex plugin remove santaclaude@santaclaude-codex
codex plugin marketplace remove santaclaude-codex
```

## เอกสารที่เกี่ยวข้อง

[รวมม็อด](../mods.md) · [ภาพรวมระบบ](../../../README.th.md) · [โหมดและพูล](../modes.md) · [แบ็กเอนด์](../backends.md)
