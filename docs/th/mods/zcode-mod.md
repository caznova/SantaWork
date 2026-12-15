# SantaWork สำหรับ ZCode (`zcode-mod`)

> 🌐 **ภาษา:** [English](../../../mods/zcode-mod/README.md) | **ภาษาไทย**

ปลั๊กอินเนทีฟสำหรับ ZCode 0.17.1 เชื่อมเซสชัน ZCode เข้ากับ SantaWork Mission Control (`http://127.0.0.1:19898`), Agent Mail (ข้ามเครื่องผ่าน **SantaWork Network `#/network`**), บริการกลาง Built-in บน CPU (Worker-Memory ที่ผ่านการคัดกรอง, Knowledge Gate, JIT Skill-Resolver และ Code-Index) รวมถึงระบบกระจายงาน DAG หลายโมเดล โดยใช้ SantaWork Core ที่คอมไพล์แล้ว (`mods/claude-mod/dist`) ในเช็กเอาต์ของคุณ (ตัวติดตั้งไม่ได้บิลด์ Core ให้)

บิลด์ Core จากรากรีโปก่อด้วย `npm --prefix mods/claude-mod run build` กฎที่สร้างขึ้นมี `verificationDiscipline` จาก `templates/boss-policy.json` (ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย) และตอบกลับตาม `response_language` ใน `config/santawork.json` (ตั้งค่าได้ใน **Settings `#/settings`**, ค่าเริ่มต้นคือ **`English`**)

## การตั้งค่าการเชื่อมต่อ (`mod-connection.json`)

`zcode-mod` อ่านไฟล์ `<mod>/config/mod-connection.json` / `santawork.config.json` (หรือค่าที่ตั้งทับใน `~/.santawork/mods/zcode-mod.json`, `~/.santawork/mod-connection.json` หรือ `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) เพื่อเชื่อมต่อไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898`), LAN IP หรือ URL สาธารณะผ่าน Tailscale Funnel / Cloudflare Tunnel คัดลอก URL เชื่อมต่อได้ในคลิกเดียวจาก **Settings (`#/settings`)** หรือแถบเครื่องมือแอป macOS หรือส่ง `--url <url> --token <tok>` ให้ `install-plugin.sh`

## ส่วนประกอบ

- **[`.zcode-plugin/plugin.json`](../../../mods/zcode-mod/.zcode-plugin/plugin.json)** — ไฟล์กำกับปลั๊กอิน ZCode (`santaclaude`)
- **`config/mod-connection.json` / [`santawork.config.json`](../../../mods/zcode-mod/santawork.config.json)** — ค่าเริ่มต้นสำหรับการเชื่อมต่อ Mission Control (`http://127.0.0.1:19898`)
- **`.claude-plugin/`** — มาร์เก็ตเพลซในเครื่อง (`.claude-plugin/marketplace.json`, `santaclaude-zcode`) สำหรับใช้กับ `zcode plugins marketplace add` และ `plugins install santaclaude@santaclaude-zcode`
- **[`hooks/hooks.json`](../../../mods/zcode-mod/hooks/hooks.json) และ [`hooks/adapter.cjs`](../../../mods/zcode-mod/hooks/adapter.cjs)** — ลงทะเบียนฮุกและแปลงข้อมูลของ ZCode ทาง stdin/stdout ให้ Core อ่านได้ (ZCode 0.17 ส่งฟิลด์แบบ snake_case ที่เข้ากันได้กับ Claude มาพร้อมฟิลด์ของตัวเอง) คำสั่งฮุกรันผ่าน `${ZCODE_PLUGIN_ROOT}/hooks/adapter.cjs` โดย `SessionStart` จะปลุก Mission Control (`:19898`) และลงทะเบียนโฟลเดอร์โปรเจกต์กับตัวเฝ้าดู Code-Index บน CPU ในโปรเซส (`scripts/ensure-project-watcher.py` — ไม่ใช้ `launchd` `.plist`) ส่วน Central Skills เริ่มต้นแบบสะอาด (`0` ทักษะ, `0` สถิติการฉีด) โดยไม่ดันทักษะจากเครื่องโฮสต์ขึ้นไปเบื้องหลังโดยอัตโนมัติ การซิงก์ทักษะต้องสั่งเองผ่าน `/santa-sync` หรือหน้า **Brain → Skills (`#/skills`)** (ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills**)
- **[`rules/AGENTS.md`](../../../mods/zcode-mod/rules/AGENTS.md)** — นโยบาย Smart Boss และดัชนีคำสั่งที่สร้างจากแม่แบบกลาง ติดตั้งไว้ระหว่าง `SANTACLAUDE:START` / `SANTACLAUDE:END` ใน `$ZCODE_HOME/AGENTS.md`
- **`skills/santa-*/SKILL.md` (ทักษะ `/santa-*` 14 รายการ)**: `santa-cancel`, `santa-diff`, `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`, `santa-pool`, `santa-remember`, `santa-review`, `santa-rotate`, `santa-run`, `santa-status`, `santa-sync`, `santa-ui` สร้างเป็น symlink ไว้ใต้ `$ZCODE_HOME/skills/`
- **`$ZCODE_HOME/santawork-root`** — ตัวติดตั้งบันทึกพาธ **รากรีโป** (ไดเรกทอรีที่มี `mods/claude-mod` หรือ `.git` ไม่ใช่ `mods/`) เพื่อให้สำเนาปลั๊กอินในแคชของ ZCode ค้นหา Core (`SANTAWORK_ROOT`) และเช็กเอาต์ได้เสมอหลังอัปเดต

## พฤติกรรมของฮุกใน ZCode 0.17.1

`hooks/hooks.json` ลงทะเบียนไว้ **7 เหตุการณ์** แต่ ZCode 0.17.1 เรียกใช้จริง **5 เหตุการณ์**:

| เหตุการณ์ | สถานะใน 0.17.1 |
|---|---|
| `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop` | ทำงานปกติ |
| `SessionEnd`, `SubagentStop` | ลงทะเบียนและมีชุดทดสอบแล้ว แต่ **รุ่น 0.17.1 ยังไม่เรียกใช้** (`zcode plugins list --json` รายงาน `plugin_hook_unsupported_event`) |

ตัวจัดการทั้งสองเหตุการณ์ท้ายมีโค้ดพร้อมและถูกทดสอบโดยตรงในชุดทดสอบแล้ว แต่ ZCode รุ่นนี้ยังไม่เรียกใช้งาน จึงไม่ควรพึ่งพาการเก็บกวาดอัตโนมัติเมื่อปิดเซสชันหรือจบเอเจนต์ย่อย ทั้งนี้ `Stop` หมายถึงจบหนึ่งรอบการตอบ ไม่ใช่จบเซสชัน ตัวเชื่อมจึงไม่นำมาใช้แทนกัน และ `plugins validate` จะตรวจเฉพาะไฟล์กำกับปลั๊กอินโดยไม่ตรวจ `hooks/hooks.json`

## ข้อจำกัดของ Smart Boss

เมื่อ Boss ทำงานในโปรเจกต์ `PreToolUse` จะปฏิเสธการกระจายงานด้วย **`Agent`, `Task`, `Workflow`, `DynamicWorkflow`** พร้อมแจ้งตำแหน่งไดเรกทอรีแผน DAG และ CLI ของ SantaWork (`/santa-run` เพื่อกระจายงานผ่านพูล `fast` และ `pinned` ด้วยฮาร์เนส `pi`/`maki` หรือ CLI แบบ Subscription `agy`/`muse`/`claude`) ข้อจำกัดนี้ใช้กับ Boss เท่านั้น โดยยกเว้นเซสชันอิสระ, เวิร์กเกอร์ swarm (`SANTA_SWARM=1`) และกรณีที่มีไฟล์ `~/.santawork/boss-mode-off`

## ตัวแปรสภาพแวดล้อม

| ตัวแปร | ความหมาย |
|---|---|
| `ZCODE_HOME` | ไดเรกทอรีโปรไฟล์ของ ZCode (ค่าเริ่มต้น `~/.zcode`) |
| `ZCODE_STORAGE_DIR` | มาร์เก็ตเพลซเนทีฟในรุ่น 0.17.1 อ่าน `STORAGE_DIR` แทน `ZCODE_HOME` ตัวติดตั้งจึงตั้งค่าให้ตรงกัน หากใช้โปรไฟล์แยกให้ export ทั้งสองตัวแปรด้วยค่าเดียวกัน |
| `ZCODE_CJS` | จุดเข้า CLI ของ ZCode (ค่าเริ่มต้น `/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs` หากไม่พบจะใช้ `zcode` บน `PATH`) |
| `SANTA_SKIP_CLI_INSTALL=1` | ติดตั้งเฉพาะกฎและลิงก์ทักษะโดยไม่แตะมาร์เก็ตเพลซเนทีฟ (ข้าม `plugins validate/marketplace add/install/enable`) |

## ติดตั้ง

จากเช็กเอาต์ SantaWork ถาวรที่มี Node.js บน `PATH` และบิลด์ `mods/claude-mod/dist/index.js` แล้ว ให้รัน:

```sh
./mods/zcode-mod/scripts/install-plugin.sh
# กรณีต้องการระบุเซิร์ฟเวอร์ LAN หรือ Tunnel:
# ./mods/zcode-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

ตัวติดตั้งจะอัปเดตเฉพาะบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` ใน `$ZCODE_HOME/AGENTS.md`, สร้างลิงก์ทักษะทั้ง 14 รายการใน `$ZCODE_HOME/skills/` โดยไม่เขียนทับไดเรกทอรีจริง, เขียน `$ZCODE_HOME/santawork-root`, ตรวจไฟล์กำกับปลั๊กอิน, ลงทะเบียนไดเรกทอรีนี้เป็นมาร์เก็ตเพลซในเครื่อง และเปิดใช้งาน `santaclaude@santaclaude-zcode` เริ่มเซสชัน ZCode ใหม่แล้วลองเรียก `/skill santa-run` ภายใต้ `~/projects/` นโยบาย Smart Boss จะอนุญาตให้แก้โค้ดเฉพาะจุดได้โดยตรง แต่ให้ส่งงานที่ทำขนานกันผ่านระบบ DAG ของ SantaWork

หากไม่พบ CLI ของ ZCode ทั้งสองช่องทาง ตัวติดตั้งจะคงกฎและลิงก์ทักษะไว้แต่ไม่เปิดใช้งานฮุก เมื่ออัปเดตหรือย้ายเช็กเอาต์ให้รันตัวติดตั้งซ้ำ สามารถตรวจสถานะ `enabled`, `hookDetails` และข้อความวินิจฉัยปลั๊กอินได้ด้วย `zcode plugins list --json`

## สร้างใหม่และตรวจสอบ

แก้ไขที่ `templates/` เท่านั้น ไม่แก้ไฟล์ Markdown ที่สร้างแล้ว จากรากรีโปให้รัน:

```sh
node scripts/render-harness.cjs --harness zcode --out mods/zcode-mod
node scripts/render-harness.cjs --harness zcode --out mods/zcode-mod --check
```

## ทดสอบ

```sh
node ./mods/zcode-mod/test/test_adapter.cjs
```

ชุดทดสอบใช้ `SANTAWORK_HOME` ชั่วคราวและบริการจำลอง ทดสอบครบทั้ง 7 เหตุการณ์ที่ลงทะเบียนไว้ (รวมถึง `SessionEnd` และ `SubagentStop`) และตรวจยืนยันข้อความ `plugin_hook_unsupported_event` ของรุ่น 0.17.1

## ปิดใช้งานหรือถอนการติดตั้ง

- **ปิดฮุกชั่วคราว** (คงกฎและลิงก์ทักษะไว้):
  `zcode plugins disable santaclaude@santaclaude-zcode`
- **ถอนการติดตั้งทั้งหมด:** ลบบล็อก `SANTACLAUDE:START` / `SANTACLAUDE:END` ออกจาก `$ZCODE_HOME/AGENTS.md`, ลบ symlink `santa-*` ทั้ง 14 รายการออกจาก `$ZCODE_HOME/skills/` และลบ `$ZCODE_HOME/santawork-root` จากนั้นหากลงทะเบียนมาร์เก็ตเพลซไว้ให้รัน `zcode plugins uninstall santaclaude@santaclaude-zcode` และ `zcode plugins marketplace remove santaclaude-zcode`

## เอกสารที่เกี่ยวข้อง

[รวมม็อด](../mods.md) · [ภาพรวมระบบ](../../../README.th.md) · [โหมดและพูล](../modes.md) · [แบ็กเอนด์](../backends.md)
