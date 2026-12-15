# SantaWork Worker CLI Backends & ความเป็นอิสระของ Harness

> 🌐 **Language:** [English](../backends.md) | **ภาษาไทย**

ม็อด Boss กำหนดช่องทางที่คุณใช้สั่งงาน ส่วนรายการโมเดลในพูลกำหนดวิธีรัน worker ตัวอย่างเช่น Boss ใน Codex หรือ Antigravity สามารถส่งงานหนึ่งไปยัง `claude/sonnet` (แบบสิทธิ์สมาชิก) และส่งอีกงานไปยังผู้ให้บริการ API ที่กำหนดเองผ่าน `maki` หรือ `pi` ได้ใน pipeline เดียวกัน

ซอร์สอ้างอิง: `mods/claude-mod/src/supervisor/cliBackends.ts`, `piWorkerExtension.ts`, `makiWorkerPlugin.lua`, `dagRunner.ts`, `cliSlots.ts`, `supervisorBridge.ts`, `dashboard/server.py`, `dashboard/svc_chat.py`, `dashboard/maki_boss_plugin.lua` และ `templates/harnesses.json`

ดูโหมดการเลือกโมเดล (`fast` / `pinned` + Jev) และนโยบาย Smart Boss Mode ได้ที่ [modes.md](modes.md), การจำกัดขอบเขต subagent ของ Claude worker ที่ [worker-subagents.md](worker-subagents.md) และระบบ Agent Mail ข้ามเครื่อง/ข้ามเซสชันที่ [agent-bus.md](agent-bus.md)

---

## 1. การเชื่อมต่อของ Boss, worker และเซิร์ฟเวอร์

### Boss Harnesses (5 Interactive IDE / CLI Mods ใต้ `mods/`)

คุยกับ SantaWork ผ่าน harness ตัวใดก็ได้จาก **5 ม็อด** โดยไม่ได้ผูกติดกับเครื่องมือตัวใดตัวหนึ่ง:

| Harness | Mod | Rules File | Slash Prefix |
|---|---|---|---|
| Claude Code | `mods/claude-mod` | `CLAUDE.md` | `/santaclaude:` |
| Antigravity | `mods/antigravity-mod` | `rules/AGENTS.md` | `/santa-` |
| Codex | `mods/codex-mod` | `AGENTS.md` | `$santa-` |
| Pi | `mods/pi-mod` | `AGENTS.md` | `/santa-` |
| ZCode | `mods/zcode-mod` | `rules/AGENTS.md` | `/santa-` |

ทั้ง 5 ม็อดใช้แกนกลางชุดเดียวกัน (`mods/claude-mod/dist`) และแม่แบบนโยบาย SSOT จาก `templates/boss-policy.json` + `templates/harnesses.json` (รวมถึงภาษาตอบกลับ `response_language` จาก `#/settings`) โดยปรับเปลี่ยนเฉพาะผิวหน้าของแต่ละ harness ได้แก่ ชื่อเครื่องมือ, hooks และคำสั่งนำหน้า

### การเลือกวิธีรัน Worker (โมเดลแบบ CLI vs โมเดลแบบ API) และแถบสีแยกผู้ให้บริการ

ฟังก์ชัน `cliFor()` แยกวิธีรันงานออกเป็น **2 เส้นทางตามรูปแบบของโมเดล** พร้อมแสดง **แถบสีแยกตามผู้ให้บริการและ Native CLI** (`--prov-color`) ในหน้า `#/pool` และ `#/providers`:

- **กรณีเลือกโมเดลแบบ CLI (`agy`, `muse`, `claude` แบบ Subscription):** ระบบจะ **ครอบและเรียกสั่งงานโปรแกรม CLI ตัวนั้นโดยตรง** ตามบัญชีสมาชิกที่เข้าสู่ระบบไว้บนเครื่อง การเปลี่ยนค่า Backend Harness จะไม่กระทบโมเดลแบบ CLI ทั้งสามกลุ่มนี้
- **กรณีเป็นโมเดลแบบ API (`#/providers` — Custom Providers):** ระบบจะใช้ **`pi`** หรือ **`maki`** เป็น **worker harness** (`engine_policy.default_cli`, ค่าเริ่มต้น `maki`) เพื่อขับเคลื่อนโมเดลผ่านปลายทาง API และพร็อกซีที่ผูกไว้ (ตัด `claude` ออกจากการเป็น harness สำหรับโมเดล API แต่ยังคงมี `claude` แบบ CLI subscription ในรายการโมเดลให้ใช้งานครบถ้วน)

![Model Pools & Pi/Maki API Worker Harness](../images/model-pools.png)

![Custom API Providers & Proxy Pool Failover](../images/custom-providers.png)

พูล `fast` เริ่มต้นวนใช้ `agy/gemini-4-hydrogen`, `claude/sonnet` และ `muse/muse-wonder-1.0` ส่วนพูล `pinned` เริ่มต้นด้วยการ์ด `general` เพียงใบเดียว ประกอบด้วย `agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet` และ `muse/muse-wonder-1.0` ซึ่งทำหน้าที่เป็นค่าเริ่มต้นทั้งสำหรับ `default_job` และ **`Default Pinned`** (`mode_routes.pinned.default_boss` ตั้งค่าได้ที่หน้า **Runs → Agents & Mail `#/agents`**, `POST /api/pools/default-pinned`)

Worker CLI ทั้ง 5 ตัวได้รับบริบทหลักชุดเดียวกันจาก `dagRunner.ts`: พรอมต์งาน, บล็อก Worker-Memory (พร้อม run token รายรอบ), สกิลที่คัดเลือกเฉพาะงาน, คำแนะนำ Code Index CLI, กฎความปลอดภัยของโปรเซสและ Git บนเครื่องที่ใช้ร่วมกัน, เพดานเวลา และ **วินัยการตรวจสอบรอบเดียว** (`WORKER_VERIFICATION_DISCIPLINE`)

### URL เชื่อมต่อม็อดและเครือข่าย Network

ม็อดแต่ละตัวอ่านค่าการเชื่อมต่อเซิร์ฟเวอร์ SantaWork (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) จาก `<mod>/config/mod-connection.json`, `~/.santawork/mod-connection.json` (รวมถึง `~/.santawork/mods/<mod>.json` และ `mods/<mod>/santawork.config.json`) และตัวแปร `SANTAWORK_DASHBOARD_URL` สามารถกดปุ่ม **Copy** เพื่อคัดลอก URL เชื่อมต่อได้ในคลิกเดียวจากหน้า **Settings (`#/settings`)** หรือแถบเครื่องมือบนแอป macOS และตรวจค่าจาก CLI ได้ด้วย `node mods/claude-mod/dist/index.js mod-config --mod <mod>`

เซิร์ฟเวอร์ SantaWork รันบริการส่วนกลางทั้งหมด (Worker-Memory + Knowledge Gate, Memory Reorganizer, Skill-Resolver และ Code-Index Watcher) บน CPU 100% ภายในโปรเซสเดียว (`~/.santawork/central/*.db`) เมื่อเชื่อมต่อหลายเครื่องในหน้า **Network (`#/network`, `/api/network/*`)** เครื่องสมาชิกจะส่งคำขอ[บริการส่วนกลาง](services.md) ไปยังเครื่อง **Master** ที่เลือกไว้โดยไม่เปลี่ยน Worker CLI บนเครื่องที่รันงาน

## 2. การตั้งค่า Backend Harness, Proxy Pool และ Custom Providers

1. **เลือก Backend Harness และกำหนดพาธ Binary (`#/pool`):** ติดตั้ง `pi` หรือ `maki` บนเครื่องที่รัน worker แล้วไปที่ **Models → Pools (`#/pool`)** เพื่อเลือก `engine_policy.default_cli` ระหว่าง **`maki`** (ค่าเริ่มต้นใน `config/santawork.json`) หรือ **`pi`** หากโปรแกรมไม่ได้อยู่ใน `PATH` มาตรฐาน สามารถกรอก **พาธไฟล์ binary ของ `Pi` และ `Maki`** (`engine_policy.cli_paths`) ได้โดยตรงในหน้าเดียวกัน (ลำดับการค้นหา: `SANTA_<CLI>_BIN` → `engine_policy.cli_paths.<cli>` → `PATH` → `~/.local/bin/<cli>`) หากติดตั้งไว้เพียงตัวเดียว ระบบจะสลับไปใช้อีกตัวให้อัตโนมัติ (โดยไม่สลับไปใช้ `claude`)
2. **จัดการพร็อกซีรวมศูนย์ใน Proxy Pool (`#/proxies`):** หากต้องเชื่อมต่อผ่านพร็อกซี ให้ไปที่ **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`)** เพื่อเพิ่มพร็อกซีแบบ HTTP, HTTPS หรือ SOCKS5 พร้อมรายชื่อโฮสต์/CIDR ที่ยกเว้น (`no_proxy`) และกด **Test Proxy** เพื่อยืนยันการทำงาน
3. **ตั้งค่าผู้ให้บริการและผูกพร็อกซีสำรองใน Custom Providers (`#/providers`):** ในหน้า **Models → Custom Providers (`#/providers`, `/api/providers*`)** กรอกรหัสผู้ให้บริการ, Base URL, API key และรูปแบบ API (`openai-completions`, `openai-responses` หรือ `anthropic-messages`) หากต้องการใช้พร็อกซี ให้เลือกผูกพร็อกซีจาก Proxy Pool ตามลำดับ (`proxy_ids`) ระบบจะส่งคำขอผ่าน `/api/provider-gateway/<id>` พร้อมสลับไปพร็อกซีตัวถัดไปอัตโนมัติ (failover) เมื่อเกิดปัญหา
4. **ดึงและคัดกรองรายการโมเดล:** บันทึกผู้ให้บริการแล้วกด **Test connection** ตามด้วย **Refresh Model List** เพื่อดึงรายการโมเดลล่าสุดจากผู้ให้บริการ (หรือเพิ่มรหัสโมเดลด้วยตนเอง) คุณสามารถเลือก **Ignore / Include** (`ignored_models`) รายโมเดลเพื่อซ่อนโมเดลที่ไม่ต้องการไม่ให้ไปแสดงในแค็ตตาล็อกของหน้า `#/pool` จากนั้นนำโมเดลที่ต้องการไปเพิ่มเข้าพูล `fast` หรือการ์ดในพูล `pinned` ได้ทันที

---

## 3. เจาะลึก: `pi` Worker Backend

### Agent Directory แยกราย Attempt (`preparePiAgentDir`)

- ทุกรอบการรันสร้างโฟลเดอร์ชั่วคราวใหม่ใต้ `~/.santawork/pi-workers/<uuid>/` (**โฟลเดอร์ `0700`, ไฟล์ `0600`**) และ **ลบทิ้งทันทีเมื่อจบการทำงาน** (รวมถึงกรณีเกิดข้อผิดพลาด)
- ภายในประกอบด้วย `models.json` ที่สร้างขึ้นใหม่, `mcp.json` เฉพาะงาน (ถ้ามี) และ symlink ไปยัง `auth.json` / `bin` จาก `~/.pi/agent` (ถ้ามี)
- กำหนดผ่านตัวแปร `PI_CODING_AGENT_DIR` จึงไม่แก้ไข `~/.pi/agent` ของผู้ใช้ และ **ไม่นำ `.pi/mcp.json` จาก repo ที่ไม่น่าเชื่อถือมารวม** เข้ากับรายการ MCP ของงาน

### `models.json` สำหรับการรันแต่ละครั้ง

- เขียนรหัสผู้ให้บริการ, Base URL ที่คำนวณแล้ว (ชี้ตรงหรือผ่าน `/api/provider-gateway/<id>` เมื่อผูก `proxy_ids`) และรูปแบบ API โดยอ้างอิงคีย์ผ่าน `$SANTA_PI_GATEWAY_KEY` โดยไม่เขียนคีย์จริงลงดิสก์
- **`contextWindow`:** `1000000` หากรหัสโมเดลมี `[1m]` นอกนั้นใช้ `200000` (`maxTokens: 32000`)

### CLI Flags ที่ Runner ใช้

```text
pi --mode json --print --no-session --no-approve --no-context-files --no-skills \
   [--skill <taskSkillsDir>] \
   (-e builtin:mcp | --no-mcp) --no-extensions -e <piWorkerExtension.js> \
   --provider <provider-id> --model <id> [--thinking <effort>]
```

- `--mode json --print`: ส่งสตรีมเหตุการณ์แบบ NDJSON (`PiStreamLog` ติดตาม `session`, `message_update`, `tool_execution_end`, `message_end`, `agent_settled`)
- `--no-session --no-approve --no-context-files --no-skills --no-extensions`: ปิดการค้นหาไฟล์รอบข้างทั้งหมด แล้วโหลดเฉพาะ `piWorkerExtension.js` จาก `mods/claude-mod/dist/supervisor/`
- `--thinking <e>`: ส่งเมื่อค่า effort อยู่ใน `minimal|low|medium|high|xhigh|max`
- ส่งเนื้อหาพรอมต์เข้าทาง `stdin`

### Telemetry, Attestation และ Turn Cap (`piWorkerExtension.ts`)

- **Live tool telemetry:** ส่ง `PreToolUse` / `PostToolUse` ไปที่ `http://127.0.0.1:<SANTA_DASHBOARD_PORT|19898>/api/events` (timeout 700ms) พร้อม `worker_cli: "pi"`, ปิดบังข้อมูลลับ (`redactWorkerSecrets`, จำกัด 4000 ตัวอักษร) และแนบ `SANTA_PARENT_SESSION` / `SANTA_TASK_ID`
- **Knowledge Gate bash attestation:** ตรวจสอบคำสั่ง `bash` ผ่าน `attestationForToolCall` → `SantaServicesBridge.attest()` (timeout 1.2s)
- **บังคับ `SANTA_PI_MAX_TURNS`:** หยุดการเรียกเครื่องมือด้วย `maxTurns reached` เมื่อจำนวนเทิร์นเกินเพดานที่ตั้งไว้ใน `maxTurns` หรือ `SANTA_WORKER_MAX_TURNS`

### Environment Variables

| Env / Config | หน้าที่ |
|---|---|
| `SANTA_PI_BIN` / `engine_policy.cli_paths.pi` | พาธไฟล์ binary `pi` (ลำดับ: `SANTA_PI_BIN` → `cli_paths.pi` ใน `#/pool` → `PATH` → `~/.local/bin/pi`) |
| `SANTA_PI_GATEWAY_KEY` | คีย์สำหรับเรียกผู้ให้บริการหรือ provider gateway รายรอบ (ไม่เขียนลงดิสก์) |
| `SANTA_PI_MODEL` | รหัสโมเดลของรอบปัจจุบัน |
| `SANTA_PI_MODEL_BADGE` | ป้ายกำกับ `provider/model` สำหรับ telemetry |
| `SANTA_PI_MAX_TURNS` | เพดานจำนวนเทิร์นแบบ opt-in ที่บังคับโดย `piWorkerExtension.ts` |

---

## 4. เจาะลึก: `maki` Worker Backend

### ไดเรกทอรี XDG แยกราย Attempt (`prepareMakiAgentDir`)

- ทุกรอบการรันสร้าง `~/.santawork/maki-workers/<uuid>/{cfg,state,data}` (`0700`/`0600`) ชี้ผ่าน `XDG_CONFIG_HOME`, `XDG_STATE_HOME` และ `XDG_DATA_HOME` แล้วลบทิ้งทั้งหมดเมื่อจบโดยไม่แตะการตั้งค่า Maki ของผู้ใช้
- ไฟล์ที่สร้างใต้ `cfg/maki/`:
  - `providers.toml` และ `plugin.toml` — กำหนด Base URL ของผู้ให้บริการและสิทธิ์ของปลั๊กอิน
  - `init.lua` — ลงทะเบียนผู้ให้บริการที่เลือก อ่านคีย์จาก `SANTA_MAKI_GATEWAY_KEY` ขณะรัน และโหลดปลั๊กอิน `santa_worker`
  - `lua/santa_worker.lua` — คัดลอกจาก `mods/claude-mod/src/supervisor/makiWorkerPlugin.lua` (Pure Lua)
  - `mcp.toml` — แปลงจาก `mcpServers` เฉพาะเมื่องานร้องขอใช้งาน MCP
  - `skills/` — symlink ไปยังสกิลที่เตรียมไว้สำหรับงานนั้น (แต่ละโฟลเดอร์มี `SKILL.md`)

### CLI Flags ที่ Runner ใช้

```text
maki --print --output-format stream-json --verbose --include-partial-messages \
     --yolo --no-commands --model <provider-id>/<id> [--max-turns N] \
     --disallowed-tools task,task_stop,task_message,question,memory,todo_write[,skill]
```

- `--output-format stream-json`: ส่งออกสตรีมรูปแบบเดียวกับ Claude (`MakiStreamLog` สืบทอดจาก `StreamJsonLog`) โดยจำแนกด้วยชื่อเครื่องมือตัวพิมพ์เล็ก (`"index"`, `"bash"`)
- `--yolo`: อนุญาตการทำงานแบบไม่โต้ตอบในขอบเขต worktree ของงาน
- `--no-commands`: ปิดคำสั่ง slash
- `--max-turns N`: เพดานจำนวนเทิร์นแบบ opt-in จากสเปก `maxTurns` / `SANTA_WORKER_MAX_TURNS`
- `--disallowed-tools`: ปิด `task,task_stop,task_message` (ป้องกัน subagent หลุดจาก telemetry), `question` (ไม่มีผู้ตอบ), `memory` (ป้องกันการข้าม Knowledge Gate) และ `todo_write` เสมอ รวมถึงปิด `skill` เมื่อไม่มีสกิลของงาน

### Pure Lua Worker Plugin (`makiWorkerPlugin.lua`)

- **Telemetry และการปิดบังความลับ:** ดัก `ToolStart`/`ToolDone` และสล็อต `tool.bash.*` เพื่อส่ง `PreToolUse`/`PostToolUse` (`worker_cli: "maki"`) แบบอะซิงโครนัสไปยัง `http://127.0.0.1:<port>/api/events` พร้อมซ่อนโทเคนและข้อมูลลับ
- **Knowledge Gate bash attestation:** ตรวจจับการบันทึกความจำใน `tool.bash.output` แล้วส่งคำยืนยันตรงไปยัง `/v1/knowledge/attestations` ด้วย Pure Lua โดยไม่ต้องเรียก Node ย่อย
- **Skill allowlist:** เมื่อตั้ง `SANTA_MAKI_ALLOWED_SKILLS` จะอนุญาตเฉพาะสกิลที่เตรียมไว้ให้แก่งานนั้นเท่านั้น

### Environment Variables

| Env / Config | หน้าที่ |
|---|---|
| `SANTA_MAKI_BIN` / `engine_policy.cli_paths.maki` | พาธไฟล์ binary `maki` (ลำดับ: `SANTA_MAKI_BIN` → `cli_paths.maki` ใน `#/pool` → `PATH` → `~/.local/bin/maki`) |
| `SANTA_MAKI_GATEWAY_KEY` | คีย์สำหรับเรียกผู้ให้บริการหรือ provider gateway รายรอบ (ไม่เขียนลงดิสก์) |
| `SANTA_MAKI_MODEL` | รหัสโมเดลของรอบปัจจุบัน |
| `SANTA_MAKI_MODEL_BADGE` | ป้ายกำกับ `provider/model` สำหรับ telemetry |
| `SANTA_MAKI_ALLOWED_SKILLS` | รายชื่อสกิลของงานที่อนุญาตคั่นด้วยจุลภาค |

---

## 5. เจาะลึก: `claude` Native Subscription Worker Backend (`provider: "claude"`)

`claude` ทำงานเป็น Native Subscription CLI สำหรับรายการโมเดลที่มี `provider: "claude"` (เช่น `claude/opus`, `claude/sonnet`, `claude/haiku`; ปรับรายการโมเดลได้ผ่าน `SANTAWORK_CLAUDE_MODELS`) โดยไม่ได้ทำหน้าที่เป็น backend harness สำหรับ Custom Providers:

- **Flags:**
  ```text
  claude --print --model <id> --output-format stream-json --verbose \
         --permission-mode bypassPermissions --settings <session-local JSON> \
         --disallowedTools EnterWorktree,ExitWorktree,Workflow \
         [--max-turns N] --include-partial-messages --disable-slash-commands \
         --strict-mcp-config --mcp-config <file|{"mcpServers":{}}> [--effort <e>]
  ```
  - `--permission-mode bypassPermissions`: ใช้สำหรับโหมดไร้หน้าจอโดยมีขอบเขตการทำงานอยู่ที่ task worktree (`cwd`)
  - `--settings`: แนบ `PreToolUse` hook แบบเฉพาะเซสชันสำหรับ `Agent|Task` เพื่อเรียก `workerSubagents.js` (`timeout: 5`, `onFailure: "block"`) ดูรายละเอียดใน [worker-subagents.md](worker-subagents.md)
  - `--disallowedTools EnterWorktree,ExitWorktree,Workflow`: ป้องกันการสร้าง worktree ซ้อนและการแตกเวิร์กโฟลว์ซ้ำซ้อน
  - `--strict-mcp-config --mcp-config`: เริ่มต้นด้วย MCP ว่างเปล่า เว้นแต่งานจะระบุ `mcpServers`
  - `--effort <e>`: รองรับ `low|medium|high|xhigh|max`
- ก่อนเรียก `claude` ตัวรันจะล้างค่า `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` และ `ANTHROPIC_API_KEY` ในสภาพแวดล้อมย่อยเสมอ เพื่อไม่ให้ค่าปลายทางภายนอกไปทับสิทธิ์การเข้าสู่ระบบแบบสมาชิกของ Claude CLI

---

## 6. เจาะลึก: `agy` & `muse` Native CLI Backends

### `agy` (Antigravity CLI)

- **Flags:** `agy --print= --input-format stream-json --output-format stream-json --model <base>-<effort> --dangerously-skip-permissions --disable-slash-commands` (ส่งพรอมต์เป็น NDJSON 1 บรรทัดทาง `stdin`)
- **การค้นหารายการโมเดล:** เรียก `agy models` ครั้งเดียวต่อโปรเซสตัวรัน (แคชตาม `PATH`) เพื่อตรวจสอบรหัส `<base>-<effort>` ที่รองรับ หากไม่มีระดับความพยายามนั้นในแค็ตตาล็อกจะข้ามไปโมเดลถัดไปทันที (ปรับค่าสำหรับการทดสอบได้ด้วย `SANTA_AGY_MODELS`)
- **การตรวจผลลัพธ์:** `AgyStreamLog` ตรวจสอบ `status: "SUCCESS"` และตรวจว่าไม่มี `denied_actions`
- **การเข้าสู่ระบบ:** รัน `agy` ในเทอร์มินัลหนึ่งครั้งเพื่อเข้าสู่ระบบ

### `muse` (Muse Code CLI)

- **Flags:** `muse exec --json --model <base หรือ base-effort> --reasoning-effort <e> --workspace <worktree> --approval-mode never --no-foreign-personal-context -- "Read and follow the instructions in <promptFile>."`
- **การส่งพรอมต์ผ่านไฟล์ส่วนตัว:** เขียนพรอมต์ลง `~/.santawork/worker-prompts/<uuid>.txt` (`0700`/`0600`) แล้วลบทิ้งหลังจบรอบ (กวาดล้างไฟล์ค้างเกิน 48 ชม. อัตโนมัติ)
- **การค้นหาแค็ตตาล็อกและข้อจำกัด Sandbox:** อ่านแค็ตตาล็อกจาก `~/.local/share/muse/model-catalog/6d657461__*.json` (`provider_id: "meta"`) ทั้งนี้ sandbox ของ Muse อนุญาตให้เขียนไฟล์เฉพาะใน `--workspace` และไม่อนุญาตให้เปิดพอร์ตรอรับการเชื่อมต่อ งานที่ระบุ `needs: ["main-checkout"]` หรือ `needs: ["sockets"]` จึงตัด `muse` ออกโดยอัตโนมัติ
- **การเข้าสู่ระบบ:** รัน `muse login` ในเทอร์มินัล

### เพดาน Concurrency ราย CLI ทั้งเครื่อง (`engine_policy.cli_concurrency`, `cliSlots.ts`)

- จำกัดจำนวน worker ต่อ CLI ที่ทำงานพร้อมกันทั้งเครื่องข้ามทุก pipeline (ค่าเริ่มต้นใน `config/santawork-default.json` คือ `{"agy": 4, "muse": 4, "claude": 4}` ส่วน CLI ที่ไม่ระบุจะไม่จำกัดจำนวน) โดยใช้ไฟล์ล็อกที่ `~/.santawork/slots/<cli>/<i>.lock` พร้อม heartbeat ทุก 15 วินาที และยึดคืนล็อกที่ค้างเกิน 60 วินาที
- งานที่เจาะจง CLI ซึ่งเต็มอยู่จะรอจนกว่าจะมีสล็อตว่าง ส่วนงานที่เลือกโมเดลจากพูลจะขยับไปเลือกโมเดลของ CLI อื่นที่ยังว่างอยู่แทน (`pick: cli_cap`)

---

## 7. ตารางเปรียบเทียบความสามารถของ Worker CLI ทั้ง 5 ตัว

| ความสามารถ | `claude` | `pi` | `maki` | `agy` | `muse` |
|---|---|---|---|---|---|
| **ประเภทผู้ให้บริการ** | สมาชิก `claude` | Custom Providers | Custom Providers | สมาชิก `agy` | สมาชิก `muse` |
| **การตั้งพาธ Binary** | `PATH` ของระบบ | `SANTA_PI_BIN` / `cli_paths.pi` ใน `#/pool` | `SANTA_MAKI_BIN` / `cli_paths.maki` ใน `#/pool` | `PATH` ของระบบ | `PATH` ของระบบ |
| **Effort flag** | `--effort <e>` (`low\|medium\|high\|xhigh\|max`) | `--thinking <e>` (`minimal\|low\|medium\|high\|xhigh\|max`) | `always_thinking = "<e>"` ใน `init.lua` | รหัส `<base>-<e>` (ตรวจกับ `agy models`) | `--reasoning-effort <e>` |
| **เขียน Worktree / `main-checkout`** | ได้ (`bypassPermissions`) | ได้ (`--no-approve`) | ได้ (`--yolo`) | ได้ (`--dangerously-skip-permissions`) | เฉพาะ worktree (ตัด `main-checkout`) |
| **Listening sockets** | ได้ | ได้ | ได้ | ได้ | ไม่ได้ (ตัดเมื่อมี `needs: ["sockets"]`) |
| **พร็อกซีผ่าน Proxy Pool (`#/proxies`)** | เชื่อมต่อตรงตามบัญชีสมาชิก | รองรับ (`proxy_ids` + failover ผ่าน `/api/provider-gateway/<id>`) | รองรับ (`proxy_ids` + failover ผ่าน `/api/provider-gateway/<id>`) | เชื่อมต่อตรงตามบัญชีสมาชิก | เชื่อมต่อตรงตามบัญชีสมาชิก |
| **Scoped MCP (`mcpServers`)** | `--strict-mcp-config --mcp-config <file>` | `mcp.json` รายรอบ + `-e builtin:mcp` | `mcp.toml` รายรอบ | ชุดของโปรเจกต์ | ชุดของโปรเจกต์ |
| **Task Skills** | โฟลเดอร์ stage + พรอมต์สกิล | โฟลเดอร์ stage + `--skill <dir>` + พรอมต์สกิล | `skills/` ใน XDG + `SANTA_MAKI_ALLOWED_SKILLS` | โฟลเดอร์ stage + พรอมต์สกิล | โฟลเดอร์ stage + พรอมต์สกิล |
| **Code Index & Worker-Memory** | ฉีดในพรอมต์ (พร้อม run token) | เหมือนกัน | เหมือนกัน | เหมือนกัน | เหมือนกัน |
| **Telemetry & Attestation** | Plugin hooks | `piWorkerExtension.ts` (Node) | `makiWorkerPlugin.lua` (Pure Lua) | Stream log | Stream log |
| **การจำกัดขอบเขต Subagent** | คง `Agent`/`Task` + hook `workerSubagents.js` ([รายละเอียด](worker-subagents.md)) | ไม่มี scoping hook | ปิดเครื่องมือ `task*` | ไม่มี scoping hook | ไม่มี scoping hook |
| **เพดาน Turn (`maxTurns`)** | `--max-turns N` (opt-in) | `SANTA_PI_MAX_TURNS` (opt-in) | `--max-turns N` (opt-in) | wall-clock watchdog | wall-clock watchdog |
| **สล็อตพร้อมกันเริ่มต้น** | 4 | ไม่จำกัด | ไม่จำกัด | 4 | 4 |
