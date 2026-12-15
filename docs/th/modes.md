# SantaWork Modes — คู่มือทุก Mode ของระบบ

> 🌐 **ภาษา:** [English](../modes.md) | **ภาษาไทย**

เอกสารนี้รวบรวม **ทุก Mode** ของ **SantaWork** แบ่งออกเป็น 2 ส่วนหลัก:

- **Part 1: Swarm Routing Modes (Pool Modes)** — `fast` และ `pinned` (+ **Jev Auto-Picker**) ซึ่งกำหนดวิธีที่แต่ละ task เลือกโมเดล สลับโมเดลสำรองเมื่อเกิดข้อผิดพลาด (relay failover) และเรียกใช้ Worker CLI backend
- **Part 2: Session Operation Modes (Harness / Boss Modes)** — Smart Boss / Free Session / No-Project / Swarm Worker / Escape Hatch ซึ่งกำกับขอบเขตอำนาจและพฤติกรรมของเซสชัน

กติกาทุกข้ออ้างอิงจากซอร์สโค้ดจริง: `mods/claude-mod/src/supervisor/modelRouter.ts`, `dagRunner.ts`, `cliBackends.ts`, `jevJobPick.ts`, `swarmMode.ts`, `config/santawork-default.json`, `templates/boss-policy.json`, `templates/harnesses.json`, `scripts/boss_policy.py` และ `scripts/render-harness.cjs`

ดูรายละเอียดเชิงลึกของ Worker CLI (`claude`, `pi`, `maki`, `agy`, `muse`) การตั้งค่า Custom Providers และ Proxy Pool ได้ที่ [backends.md](backends.md), การจำกัดขอบเขต subagent ของ Claude worker ที่ [worker-subagents.md](worker-subagents.md) และระบบ Agent Mail ข้ามเครื่อง/ข้ามเซสชันที่ [agent-bus.md](agent-bus.md)

---

# Part 1: Swarm Routing Modes (Pool Modes)

SantaWork ตัดพูลแบบสุ่มถ่วงน้ำหนักเดิม (`normal` / `shared_pool`) และตัวกลางภายนอกออกทั้งหมด เหลือเพียง **2 โหมดพูลที่ชัดเจน** คือ **`fast`** และ **`pinned`** ซึ่งตั้งค่าอยู่ใน `config/santawork.json` (ไม่ติดตามโดย Git; สร้างเริ่มต้นอัตโนมัติจาก `config/santawork-default.json`) ภายใต้คีย์ `mode_routes`, `custom_providers`, `proxy_pool`, `jev` และ `engine_policy` โดยตัวจัดเส้นทางจะ **โหลดค่าใหม่ตามเวลาแก้ไขไฟล์ (`mtime`) อัตโนมัติทุกครั้งที่เลือกโมเดลหรือทำ relay** (`ModelRouter.refreshIfDirty`) โดยไม่ต้องรีสตาร์ตเซิร์ฟเวอร์

ทั้งสองพูลเก็บชื่อโมเดลของ `agy` และ `muse` เป็น **ชื่อฐาน (base name)** โดยไม่มีส่วนต่อท้ายระดับความพยายาม (เช่น `gemini-4-hydrogen`, `gemini-4-carbon`, `muse-wonder-1.0`) หากในไฟล์มี suffix เก่าอย่าง `-minimal|-low|-medium|-high|-xhigh|-max` ระบบจะตัดออกตอนโหลดและยุบรายการที่ซ้ำในพูลหรือการ์ดเดียวกันให้เหลือรายการแรก พร้อมแสดง **แถบสีแยกตาม Provider และ Native CLI** (`--prov-color`) ในหน้า `#/pool` และ `#/providers`

## `fast` Mode — Round-Robin เน้นความเร็ว

- **กติกาเลือกโมเดล:** วนตามลำดับ (round-robin) อย่างเท่าเทียมกันตามรายการใน `mode_routes.fast.rotation` คีย์ `weight` หรือ `effort` รายรายการจะถูกละไว้ ทุกโมเดลที่พร้อมใช้งานและไม่ติด cooldown จะได้รับรอบเท่ากัน
- **รายการเริ่มต้น:** ประกอบด้วยโมเดลสิทธิ์สมาชิก (subscription) 3 รายการ ได้แก่ `agy/gemini-4-hydrogen`, `claude/sonnet` และ `muse/muse-wonder-1.0` (สามารถเพิ่มโมเดลจาก Custom Providers เข้ามาในรายการหมุนเวียนได้)
- **Cursor:** บันทึกแยกต่อ pipeline (`scope = pipelineId`, ไฟล์ `~/.santawork/pool-fast-<scope>.json`) ทำให้งานถัดไปใน pipeline เดียวกันขยับไปใช้โมเดลลำดับถัดไปทันที
- **Effort:** อ่านจากระดับพูล `mode_routes.fast.effort` (`low` | `medium` | `high`; ค่าเริ่มต้นใน `config/santawork-default.json` คือ `medium` และหากไม่ระบุคีย์นี้เลยโค้ดจะใช้ `low`) โดยค่า `"effort"` ราย task ในไฟล์สเปกจะถูกละไว้เมื่อรันในพูล `fast`
- **หมุนคิวด้วยตนเอง (`/santa rotate [fast]`):** ข้ามคิวโมเดล `fast` ตัวถัดไป 1 รอบเพื่อให้การส่งงานครั้งต่อไปตกที่โมเดลถัดไป คำสั่งนี้มีผลเฉพาะพูล `fast` เท่านั้น (เนื่องจาก `pinned` ใช้การสุ่ม จึงไม่มีคิวลำดับถัดไปให้ทำนาย — `peek()` คืน `null`)
- **Critical-path fast boost:** งานที่มีงานอื่นรอพึ่งพาอยู่ (`dependsOn`) จะ **ขอใช้พูล `fast` โดยอัตโนมัติ** เมื่อไม่ได้ระบุโหมดไว้ในระดับ task, CLI หรือ spec (`swarmMode.assignModes`: `modeReason = "blocks <taskId>, ..."`)

```json
{
  "mode_routes": {
    "enabled": ["fast", "pinned"],
    "fast": {
      "effort": "medium",
      "rotation": [
        { "provider": "agy", "model": "gemini-4-hydrogen" },
        { "provider": "claude", "model": "sonnet" },
        { "provider": "muse", "model": "muse-wonder-1.0" }
      ]
    }
  }
}
```

## `pinned` Mode — การ์ดงาน (Job Cards)

- **การ์ดงาน (`mode_routes.pinned.cards`):** เปิดใช้งานอยู่เสมอ โดยแต่ละการ์ดประกอบด้วย `title`, `description`, รายชื่อหมวดงาน (`names` ซึ่งแต่ละชื่อมี `description` เฉพาะตัวได้) และรายการโมเดล (`models`) ที่ใช้ร่วมกันทั้งการ์ด ค่าเริ่มต้นของระบบเริ่มต้นด้วยการ์ด **`general`** เพียงใบเดียว (`agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet`, `muse/muse-wonder-1.0`)
- **กติกาเลือกโมเดล — สุ่มแบบสม่ำเสมอพร้อมหลีกเลี่ยงโมเดลที่เพิ่งล้มเหลว (`pickPinnedCandidate`):** โหมด `pinned` **ไม่ได้** เลือกเรียงตามลำดับบรรทัดแบบตายตัว แต่จะ **สุ่มด้วยโอกาสเท่ากัน (uniform random)** จากโมเดลที่ผ่านเงื่อนไขและไม่ติด bench ในการ์ดนั้น โดย **ให้ความสำคัญกับกลุ่มโมเดลที่ไม่ได้ล้มเหลวเมื่อเร็ว ๆ นี้** ข้ามงานและข้าม pipeline:
  - ประวัติความล้มเหลวล่าสุดเก็บไว้ที่ `~/.santawork/pinned-recent-failures.json` มีอายุเริ่มต้น **10 นาที** (`PINNED_RECENT_FAILURE_TTL_MS`, ปรับได้ผ่าน `engine_policy.pinned_failure_avoid_minutes`)
  - เป็นการ **หลีกเลี่ยงแบบอ่อน (soft avoidance)** เท่านั้น ไม่ได้ bench โมเดลและไม่แก้ไข `model-cooldowns.json`
  - หากทุกโมเดลในการ์ดเพิ่งล้มเหลวภายในช่วง TTL ระบบจะหลีกเลี่ยงตัวที่เพิ่งล้มล่าสุดก่อน (ถ้ายังมีตัวเลือกอื่น) มิฉะนั้นจะสุ่มจากทุกตัวในการ์ด
  - ทันทีที่โมเดลใดทำงานสำเร็จ ระบบจะล้างประวัติความล้มเหลวล่าสุดของโมเดลนั้นทันที (`clearPinnedFailure`)
- **Relay ภายในการ์ดเดิมเท่านั้น (`failover`):** เมื่อเกิดข้อผิดพลาดที่กู้คืนได้ ระบบจะสุ่มจากโมเดลที่ **ยังไม่ได้ลอง** ภายในการ์ดใบเดิมเท่านั้น หากลองครบทุกโมเดลในการ์ดแล้วยังไม่สำเร็จ งานนั้นจะล้มเหลวโดย **ไม่ข้ามไปพูล `fast`**
- **Effort ราย task:** กำหนดผ่าน `"effort"` ในสเปก (`"low"` | `"medium"` | `"high"`, ค่าเริ่มต้น `"medium"` หากไม่ระบุ) มีเฉพาะพูล `pinned` เท่านั้นที่นำค่า `"effort"` ราย task ในสเปกไปใช้งาน
- **`default_job` และ **`Default Pinned`** (`default_boss`):**
  - ชื่อ job ต้องตรงรูปแบบ `^[a-z0-9][a-z0-9_-]{0,31}$` โดยระบบใช้ `default_job` เมื่อทั้ง task และ spec ไม่ได้ระบุ `"job"`
  - **`Default Pinned`** (`mode_routes.pinned.default_boss`): กำหนดการ์ดโมเดลเริ่มต้นที่ Agent Mail ใช้เปิดเซสชัน Boss ใหม่ ตั้งค่าได้ที่หน้า **Runs → Agents & Mail (`#/agents`)** (`POST /api/pools/default-pinned`)
- **การตรวจความถูกต้องและชื่อซ้ำ:** หากมีชื่อ job ซ้ำกันข้ามการ์ด ระบบจะแจ้งเตือนตอนโหลดและ **ปฏิเสธการรันทันทีหากสเปกอ้างถึงชื่อที่ซ้ำนั้น** หากระบุชื่อ job ที่ไม่มีอยู่จริง ระบบจะแจ้งข้อผิดพลาดพร้อมแสดงรายชื่อที่ถูกต้องแยกตามการ์ด (`jobsGroupedByCard`)

```json
{
  "mode_routes": {
    "enabled": ["fast", "pinned"],
    "pinned": {
      "jev": false,
      "default_job": "general",
      "default_boss": "general",
      "cards": [
        {
          "title": "general",
          "description": "General software engineering, analysis, debugging, and operations tasks.",
          "names": [
            { "name": "general", "description": "Default general-purpose job card." }
          ],
          "models": [
            { "provider": "agy", "model": "gemini-4-carbon" },
            { "provider": "claude", "model": "opus" },
            { "provider": "claude", "model": "sonnet" },
            { "provider": "muse", "model": "muse-wonder-1.0" }
          ]
        }
      ]
    }
  }
}
```

**ลำดับการหาชื่อ `"job"`:** task `"job"` > spec `"job"` > `mode_routes.pinned.default_job` (เมื่อเปิดใช้ Jev ค่า `"job"` ที่ระบุใน task หรือ spec จะทำหน้าที่เป็นคำใบ้ *suggested job hint* ให้แก่ Jev)

## Jev Auto-Picker — ตัวเลือกหมวดงานอัตโนมัติ (`#/settings`, `/api/jev`)

เมื่อเปิดใช้ `mode_routes.pinned.jev: true` งานที่เข้าสู่พูล `pinned` ครั้งแรกจะให้ **Jev** ช่วยจำแนกชื่อหมวดงาน (`name`) ที่เหมาะสมที่สุดจากการ์ดทั้งหมดผ่านคำถามแบบ Choice ข้อเดียว:

- **การตั้งค่าใน Settings (`#/settings`, `/api/jev`):** กำหนดค่าในบล็อก `jev` ของ `config/santawork.json` โดยค่าเริ่มต้นคือ **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`, ส่ง `Authorization: Bearer public` หรือใช้คีย์ที่กำหนดเองใน `~/.santawork/provider-secrets.json` / `OPENCODE_API_KEY`) พร้อมตัวเลือกพรีเซ็ตสำหรับ **TypeSafe Cloud** (`https://api.typesafe.ai/v1/systemone`, `jev-latest`), **Vercel AI Gateway** และ **Custom URL** รวมถึงผูก `proxy_ids` จาก Proxy Pool และกดปุ่ม **Test Jev** เพื่อทดสอบการเชื่อมต่อได้ทันที
- **ตัวเลือกและเพดานเวลา:** รองรับชื่อหมวดงานรวมกันทุกการ์ดสูงสุด **254 ชื่อ** (`MAX_JEV_JOB_NAMES`) รันผ่านสคริปต์ช่วยในเครื่อง `mods/claude-mod/scripts/jev_job_pick.py` ภายใต้เพดานเวลาแข็ง **5 วินาที** (`SIGKILL` ทันทีเมื่อหมดเวลา) หากเส้นทางหลักล้มเหลวและมีคีย์ TypeSafe ระบบสามารถสลับไปเรียก TypeSafe สำรองได้อัตโนมัติ
- **ขอบเขตข้อมูลที่ส่งออก (Privacy Guarantee):** ส่งเฉพาะ `jevStateText` ที่สร้างใน `dagRunner.ts` ได้แก่ **ชื่อเรื่องงาน + เนื้อหาพรอมต์ 500 ตัวอักษรแรก + คำใบ้ชื่อ job (ถ้ามี) + รายชื่อและคำอธิบายหมวดงาน** เท่านั้น ไม่ส่งบล็อกความจำ บันทึกส่งต่องาน หรือพรอมต์สกิลออกไปเด็ดขาด
- **Fallback ที่ไม่ทำให้งานค้าง:** หาก Jev ตอบว่าไม่ตรงหมวดใดเลย หรือเกิดข้อผิดพลาด/หมดเวลา ตัวรันจะถอยกลับไปใช้ `task.job > spec.job > default_job` ทันทีพร้อมบันทึก log ชัดเจน และในการทำ relay ครั้งถัดไปของงานเดิมจะยังคงใช้การ์ดใบเดิมที่เลือกไว้ตั้งแต่รอบแรก ทุกการเลือกบันทึกลง `~/.santawork/model-attempts.jsonl`

## Mode Ticks (`mode_routes.enabled`) และลำดับการตัดสินใจเลือกพูล

- **การเปิด/ปิดพูล (`mode_routes.enabled`):** พูล **`pinned` เปิดใช้งานอยู่เสมอ** ส่วนพูล **`fast`** สามารถเลือกเปิดหรือปิดได้จากหน้า `#/pool` (ค่าเริ่มต้นคือ `["fast", "pinned"]`) ระบบอ่านค่าสดจากไฟล์ทุกครั้งที่เลือกโมเดลโดยไม่ฆ่างานที่กำลังรันอยู่
- **ขั้นที่ 1 — พูลที่งานร้องขอ (ตรึงตอนเริ่มด้วย `swarmMode.assignModes`, เงื่อนไขแรกชนะ):**
  1. `"mode"` ของ task (หาก task ระบุ `"job"` โดยไม่ระบุ `"mode"` จะถือว่าขอ **`pinned`** อัตโนมัติ แต่หากระบุ `"job"` คู่กับ `mode: "fast"` จะเกิดข้อผิดพลาดทันทีตอนเริ่มจาก `jobModeConflict`)
  2. แฟล็ก CLI `--mode fast|pinned` (ค่าอื่นที่ไม่รู้จักจะแจ้งข้อผิดพลาดทันที ไม่ fallback เงียบ)
  3. `"mode"` ระดับบนสุดของไฟล์สเปก
  4. กฎสายวิกฤต (dependency rule): งานที่มีงานอื่น `dependsOn` อยู่จะขอ **`fast`** อัตโนมัติ
  5. ไม่ได้ระบุ (`null`)
- **ขั้นที่ 2 — พูลที่ใช้งานจริง (`resolvePool` ประเมินสดทุกครั้งที่เลือกและส่งต่อ):**
  - หากพูลที่ขอเปิดใช้งานอยู่ → ใช้พูลนั้น
  - หากพูล `fast` ถูกปิดไว้ หรือไม่ได้ร้องขอพูลใดเป็นพิเศษ → ส่งเข้าพูลลำดับความสำคัญสูงสุดคือ **`pinned`** (`pinned > fast`) พร้อมบันทึกเหตุผลใน log เช่น `pool: pinned (requested fast, fast disabled)`

## ตัวกรอง Provider, Custom Providers, Proxy Pool และ `default_cli`

- **Native Subscription CLIs (`agy`, `muse`, `claude`):** รันผ่านโปรแกรม CLI และบัญชีสมาชิกของแต่ละค่ายโดยตรง (สงวนรหัส `agy`, `muse`, `claude` ไว้สำหรับ Native CLI เสมอ)
- **Custom Providers (`#/providers`) และ Proxy Pool (`#/proxies`):** ผู้ให้บริการ API ที่กำหนดเองแต่ละรายมีรหัส slug ของตนเอง สามารถเลือกผูกพร็อกซี HTTP/HTTPS/SOCKS5 จาก **Settings → Proxy Pool (`#/proxies`)** เป็นลำดับ (`proxy_ids`) เพื่อให้ระบบสลับพร็อกซีสำรองอัตโนมัติผ่าน `/api/provider-gateway/<id>`, กด **Refresh Model List** เพื่อดึงรายการโมเดล และตั้ง **Ignore / Include** (`ignored_models`) เพื่อซ่อนบางโมเดลจากหน้า `#/pool`
- **Backend Worker Harness (`engine_policy.default_cli` และ `cli_paths`):** โมเดลจาก Custom Providers ทั้งหมดจะถูกรันผ่าน **`"maki"`** (ค่าเริ่มต้น) หรือ **`"pi"`** เท่านั้น (ไม่ใช้ `claude` เป็น backend harness สำหรับ Custom Providers) หากเครื่องไม่มี binary ของตัวที่เลือกแต่มีอีกตัวติดตั้งอยู่ ระบบจะสลับไปใช้อีกตัวให้อัตโนมัติ สามารถกำหนดพาธไฟล์ binary ของ `Pi` และ `Maki` แบบเจาะจงได้ใน `engine_policy.cli_paths` จากหน้า **Models → Pools (`#/pool`)** ดูรายละเอียดใน [backends.md](backends.md)
- **ตัวกรองรายงานและ Cooldown (`allowProviders` / `excludeProviders` และ `model-cooldowns.json`):** จำกัดรหัสผู้ให้บริการราย task ได้ทั้งตอนเลือกครั้งแรกและตอนทำ relay ส่วนโมเดลที่ชนเพดานโควตาหรือบริการขัดข้องจะถูกพักชั่วคราว (bench) ข้ามทุกพูลใน `~/.santawork/model-cooldowns.json`

## Task Execution Modes & Modifiers

| ฟิลด์ / แฟล็ก | ความหมาย |
|---|---|
| `"type": "llm_worker"` + `"prompt"` | งาน LLM ส่งให้ Worker CLI ตามพูลและ `default_cli` |
| `"type": "script_only"` + `"command"` | งานคำสั่งเชลล์แบบไม่ใช้โทเคน (งานใดที่มี `"command"` จะรันเป็นสคริปต์เสมอ) |
| `"provider"` + `"model"` | เจาะจงผู้ให้บริการและโมเดลโดยตรงโดยข้ามการสุ่ม/หมุนคิวจากพูล (ยังคงตรวจ `allowProviders`/`excludeProviders`/`needs`) |
| `"allowProviders"` / `"excludeProviders"` | จำกัดรายการผู้ให้บริการที่อนุญาตหรือยกเว้นราย task ทั้งตอนเลือกครั้งแรกและทุก relay |
| `"needs": [...]` | ความสามารถพิเศษที่งานต้องการ ได้แก่ `main-checkout` (เขียน/build ใน main checkout), `sockets` (เปิดพอร์ตรอรับการเชื่อมต่อ) และ `unity` (รวมโฟลเดอร์ `Library` ของ Unity ใน build cache แม้เป็นงานสคริปต์) ทั้งนี้ `main-checkout` และ `sockets` จะ **ตัด `muse` ออกอัตโนมัติ** เนื่องจากข้อจำกัด sandbox ของ Muse |
| `"exclusive": true` หรือ `"<key>"` | ล็อก mutex ทั้งเครื่องเพื่อรันเรียงคิวทีละงานข้าม pipeline (`true` ใช้คีย์ `default`) |
| `"base": "<taskId>"` | แตก worktree ใหม่จาก **คอมมิตสุดท้ายของ `<taskId>`** (เพิ่มเข้า `dependsOn` ให้อัตโนมัติ ส่งต่อเฉพาะสิ่งที่คอมมิตแล้ว) |
| `"dependsOn": [...]` + `"onUpstreamFailure": "run"` | ลำดับการพึ่งพาใน DAG (ค่าเริ่มต้นเมื่องานต้นทางล้มเหลวคือยกเลิกงานปลายทาง `cancel`) |
| `--after <pipelineId>` (หรือ `"after"` ในสเปก) | รอให้ pipeline ก่อนหน้าสูงสุด 20 รายการจบก่อนเริ่ม (`afterPolicy`: `completed` หรือ `finished`) |
| `--resume <pipelineId>` | รันต่อจาก pipeline เดิมโดยใช้ worktree ที่ยังค้างอยู่ (`continueWorktree`) พร้อมบันทึกส่งต่องานขนาดจำกัด |
| `--parallel N` | จำนวน task สูงสุดที่รันพร้อมกันใน pipeline (ค่าเริ่มต้น `4` และจำกัดตาม `engine_policy.cli_concurrency` ราย CLI ทั้งเครื่อง) |
| `"worktree": "none"` | ไม่สร้าง Git worktree แต่รันในโฟลเดอร์ชั่วคราวส่วนตัวโดยมี `SANTA_REPO` ชี้ไปยัง main checkout |
| `"idleTimeoutMinutes"` / `"maxDurationMinutes"` / `"maxTurns"` | เพดานเวลาเงียบต่อรอบ / เพดานเวลารวมทั้งงานข้ามทุก relay / เพดานจำนวนเทิร์นแบบ opt-in (`--max-turns` บน `claude`/`maki`, `SANTA_PI_MAX_TURNS` บน `pi`) |
| `"mcpServers": ["name"]` | รายชื่อ MCP server ที่อนุญาตเฉพาะงานสำหรับ `claude`, `pi` และ `maki` (ละไว้บน `agy`/`muse` ซึ่งใช้ชุดของโปรเจกต์) |

## ตัวอย่าง JSON Spec

**`fast` (งานเร่งด่วนเน้นความเร็ว):**

```json
{
  "name": "hotfixes",
  "mode": "fast",
  "tasks": [
    { "id": "fix", "title": "Fix flaky test", "type": "llm_worker", "prompt": "..." },
    { "id": "test", "title": "Run tests", "type": "script_only", "command": "npm test", "dependsOn": ["fix"] }
  ]
}
```

**`pinned` แบบระบุหมวดงานเอง:**

```json
{
  "name": "rca-and-land",
  "mode": "pinned",
  "job": "general",
  "tasks": [
    { "id": "rca", "title": "Root-cause the regression", "type": "llm_worker", "prompt": "...", "job": "general", "effort": "high" },
    { "id": "verify", "type": "script_only", "command": "npm test", "dependsOn": ["rca"] },
    { "id": "land", "type": "script_only", "command": "./scripts/land.sh", "dependsOn": ["verify"], "needs": ["main-checkout"], "exclusive": true }
  ]
}
```

**`pinned` แบบให้ Jev เลือกหมวดงานอัตโนมัติ (เมื่อเปิด `"jev": true`):**

```json
{
  "name": "auto-categorized",
  "tasks": [
    { "id": "work", "title": "Fix currency rounding in the order flow", "type": "llm_worker", "prompt": "..." }
  ]
}
```

**Mixed DAG (ผสมหลายโหมดใน pipeline เดียว):**

```json
{
  "name": "feature-land",
  "tasks": [
    { "id": "design", "type": "llm_worker", "prompt": "...", "mode": "fast" },
    { "id": "impl", "type": "llm_worker", "prompt": "...", "dependsOn": ["design"], "job": "general", "effort": "medium" },
    { "id": "impl2", "type": "llm_worker", "prompt": "...", "dependsOn": ["design"] },
    { "id": "test", "type": "script_only", "command": "npm test", "dependsOn": ["impl", "impl2"] },
    { "id": "land", "type": "script_only", "command": "./scripts/land.sh", "dependsOn": ["test"], "needs": ["main-checkout"], "exclusive": true, "base": "impl" }
  ]
}
```

---

# Part 2: Session Operation Modes (Harness / Boss Modes)

นโยบายเซสชันทั้งหมดสร้างจากต้นฉบับเดียว (Single Source of Truth): `templates/boss-policy.json` + `templates/harnesses.json` เรนเดอร์ผ่าน `scripts/render-harness.cjs` (Node.js) และ `scripts/boss_policy.py` (Python) โดยตรวจความตรงกันแบบ byte-for-byte ด้วย `tests/harness_templates.test.js`

ภาษาที่ Boss ใช้ตอบกลับมนุษย์ไม่ได้บังคับเป็นภาษาไทยตายตัวในพรอมต์อีกต่อไป แต่ดึงค่าจาก **`Human Response Language` (`response_language`)** ในหน้า **Settings (`#/settings`)** ซึ่งมีค่าเริ่มต้นเป็น **`English`** และผู้ใช้สามารถเลือกเปลี่ยนเป็นภาษาไทยหรือภาษาอื่นได้ตลอดเวลา

## Smart Boss Mode (เซสชันในโปรเจกต์ — `~/projects/*` หรือ `SANTACLAUDE_PLANS_DIR`)

เซสชันที่มี `cwd` อยู่ใต้โฟลเดอร์รากของโปรเจกต์ เช่น `~/projects/` (หรือตั้งค่า `SANTACLAUDE_PLANS_DIR`) จะจัดเป็น **project session** (`session_kind() == "project"`) และได้รับนโยบาย Smart Boss Mode ครบชุด:

- **Direct Execution (ทำเองโดยตรง ไม่ต้องเปิด Swarm):** ใช้สำหรับตอบคำถาม, ตรวจอ่านโค้ดแบบ read-only, งานช่วยด้าน UI/สื่อแบบโต้ตอบ, งานแก้ไขเดี่ยว หรือการแก้ไข **1–4 ไฟล์ภายในระบบย่อยเดียว** โดยเน้นการออกแบบที่เรียบง่ายที่สุด (YAGNI) ไม่สร้างเลเยอร์ครอบหรือแตก pipeline หลายขั้นเกินจำเป็น
- **Auto-Dispatch Swarm Condition:** สั่งรัน Swarm อัตโนมัติโดยไม่ต้องรอคำสั่ง `/santa run` **เฉพาะเมื่องานได้ประโยชน์จากการรันขนานหรือแยก worktree จริง ๆ** ได้แก่:
  1. มี **2+ งานย่อยที่เป็นอิสระและทำขนานกันได้**
  2. เป็น pipeline หลายขั้นตอน (`llm_worker` + `script_only` + งานรวมผลลัพธ์)
  3. งาน refactor ข้ามหลายระบบย่อยตั้งแต่ **5+ ไฟล์ขึ้นไป**
  4. เจ้าของสั่งให้รัน Swarm โดยตรง
- **เครื่องมือ Native Fan-Out ที่ถูกปิดกั้นในเซสชันโปรเจกต์** (ตาม `templates/harnesses.json`):

| Harness | Mod | Rules File | เครื่องมือ Native Fan-Out ที่ถูกบล็อก |
|---|---|---|---|
| Claude Code | `mods/claude-mod` | `CLAUDE.md` | `Agent`, `Task`, `Workflow`, `mcp__terminal__run_in_terminal` |
| Antigravity | `mods/antigravity-mod` | `rules/AGENTS.md` | `swarm`, `run_workflow`, `invoke_subagent (TypeName: self on branch/share)` |
| Codex | `mods/codex-mod` | `AGENTS.md` | `spawn_agent (parallel worktree fan-out)` |
| Pi | `mods/pi-mod` | `AGENTS.md` | `subagent` |
| ZCode | `mods/zcode-mod` | `rules/AGENTS.md` | `Agent`, `Task`, `Workflow` |

- **ขั้นตอนการสั่งรัน Swarm:**
  1. เขียนสเปก JSON ที่กระชับและชัดเจนลงใน `{plans_dir}` (`~/work/<project>-work/plans` หรือ `SANTACLAUDE_PLANS_DIR`) กำหนด `scope` ไม่ให้ทับซ้อนกัน ระบุเกณฑ์รับงานที่ตรวจสอบได้ (ผูก `goalId`/`milestoneId` เมื่อทำงานภายใต้ Project Goal และใช้ `script_only` สำหรับการตรวจเชิงกลไก)
  2. รัน `node "<santa_cli>" run <spec.json> [--parallel N] [--goal <goalId> --milestone <M#>]` (ละ `--mode` ไว้เว้นแต่เป็นงานด่วนให้ใส่ `--mode fast`) แล้วเปิด `wait <pipelineId>` แบบเบื้องหลังทันที (ยกเว้นแชต Pi/Maki บนแดชบอร์ดซึ่ง watcher จะปลุกอัตโนมัติเมื่อ pipeline จบ) แจ้ง `pipelineId` ตามภาษา `response_language` แล้วจบเทิร์นโดยไม่วนโพลเอง
  3. ตรวจสอบผลลัพธ์จริงจาก `.worktrees/`, `<taskId>.summary.json`/`.log`, `git diff` และผลการทดสอบ (ไม่เชื่อเฉพาะคำรายงานของ worker) แล้วสรุปผลราย task ได้แก่ โมเดล, สถานะ, เวลาที่ใช้, จำนวน relay และงานที่เหลือ
  4. **การเก็บกวาดหลังจบงาน (Post-task cleanup):** หลังรวมโค้ดแล้ว ให้ลบเฉพาะ worktree ของงานที่เสร็จแล้ว ปิดและลบ simulator/emulator/container/volume ที่งานนั้นสร้างขึ้น และลบเฉพาะไฟล์ชั่วคราวของงานใน `{work_dir}`
- **วินัยการตรวจสอบ (`verificationDiscipline`):** รันเฉพาะการตรวจที่เกี่ยวข้องกับ diff จริงเพียง **ครั้งเดียวต่อโค้ดแต่ละรุ่น** (build/typecheck, unit/integration tests ที่เกี่ยวข้อง, lint) ข้ามชุดทดสอบที่ไม่เกี่ยวข้อง ข้ามการ build ใหม่เมื่อแก้เฉพาะเอกสาร และไม่สร้างขั้นตอนตรวจซ้ำหรือรายการ SHA-256 เกินจำเป็น รันซ้ำเฉพาะเมื่อโค้ดส่วนที่เกี่ยวข้องเปลี่ยน การตรวจไม่ผ่าน หรือหลักฐานยังไม่ครบ
- **ความต่อเนื่องและความเป็นอิสระ (`continuity` & `autonomy`):**
  - สำหรับงานหลาย milestone ให้ลงทะเบียนและอัปเดต **Project Goal** (`goal create|milestone|complete` หรือ `goal block --reason`) จนครบ 100% รัน milestone ที่ไม่ชนกันแบบขนาน และจำกัดรอบตรวจแก้ (review/fix loop) ไม่เกิน **2 รอบ**
  - ดำเนินการตามคำสั่งทั้งในเครื่องและข้ามเครื่องผ่าน Agent Mail จนเสร็จสมบูรณ์โดยไม่หยุดถามยืนยันกลางคัน เลือกค่าเริ่มต้นที่สมเหตุสมผลและแจ้งสมมติฐานสั้น ๆ 1 บรรทัด จะถามเฉพาะเมื่อความต้องการกำกวมจนการเดาผิดจะทำให้งานเสียหายหรือต้องรื้อทำใหม่จำนวนมากเท่านั้น

## Free Session Mode (อยู่นอกโฟลเดอร์โปรเจกต์)

- เมื่อเปิดเซสชันนอกโฟลเดอร์รากของโปรเจกต์ (เช่น นอก `~/projects/*`) การบังคับส่งงานผ่าน Smart Boss จะ **ปิดอยู่** สามารถแก้ไฟล์ รันคำสั่ง และเรียก subagent พื้นเมืองได้โดยตรงในพื้นที่นั้น และตอบกลับด้วยภาษาตาม `response_language`

## No-Project Mode (Dashboard Chat ที่ไม่ผูกโปรเจกต์)

- แชตบนแดชบอร์ดที่ไม่ได้ผูกกับโฟลเดอร์โปรเจกต์ใช้สำหรับการสนทนาและประสานงานเท่านั้น (`no_project=True`) ห้ามสร้างไฟล์สเปกหรือแตก worktree ในโฟลเดอร์นั้น หากต้องการสั่งงานโปรเจกต์ให้เปลี่ยนโฟลเดอร์ (`cd`) เข้าไปยังโปรเจกต์เป้าหมายก่อน
- `no_project` และ `free_session` ไม่สามารถเปิดซ้อนกันได้

## Swarm Worker Mode (`SANTA_SWARM=1`)

- Worker แบบไร้หน้าจอที่ `dagRunner` เปิดขึ้นใน task worktree จะได้รับ `SANTA_SWARM=1` ทำให้นโยบาย Smart Boss และตัวกั้นเครื่องมือของ Boss ถูกข้ามทั้งหมด
- ตัวแปรระบุตัวตน (`SANTA_PARENT_SESSION`, `SANTA_TASK_ID`, `SANTA_RUN_ID`, `SANTA_ROLE`, `SANTA_PIPELINE_ID`, `SANTA_PROJECT`) ใช้สำหรับส่ง telemetry และระบุผู้ส่งใน Agent Mail
- Worker ทุกตัวยังคงอยู่ภายใต้กฎความปลอดภัยบนเครื่องที่ใช้ร่วมกัน (ห้ามใช้ `pkill`/`killall` ตามชื่อโปรเซส ห้ามลบ worktree อื่นหรือแตะนอกขอบเขตงาน) และใช้วินัยการตรวจสอบรอบเดียวเช่นเดียวกับ Boss

## Checker Mode และ Human Escape Hatch (`~/.santawork/boss-mode-off`)

- **Checker Mode:** เซสชันตรวจสอบผลลัพธ์แบบอ่านอย่างเดียว เปรียบเทียบผลที่รายงานกับไฟล์จริงและผลทดสอบโดยไม่แก้ไฟล์ ไม่สั่งงานต่อ และไม่ส่งจดหมายเพิ่ม
- **Escape Hatch:** หากสร้างไฟล์ `~/.santawork/boss-mode-off` ระบบจะ **ปิดนโยบาย Smart Boss Mode และตัวกั้นเครื่องมือในทั้ง 5 harness ทันที** ลบไฟล์นี้ออกเมื่อต้องการเปิดใช้งานตามปกติ

| Mode | เงื่อนไขที่เกิด | Smart Boss Routing | ขอบเขต |
|---|---|---|---|
| **Smart Boss** | `cwd` อยู่ในโปรเจกต์ หรือตั้ง `SANTACLAUDE_PLANS_DIR` | เปิด (ทำตรงงานเดี่ยว 1–4 ไฟล์ในระบบย่อยเดียว / auto-swarm เมื่องานขนานหรือ 5+ ไฟล์ข้ามระบบย่อย) | โปรเจกต์ที่ผูกอยู่ |
| **Free Session** | `cwd` อยู่นอกโฟลเดอร์รากของโปรเจกต์ | ปิด | นอกโฟลเดอร์โปรเจกต์ |
| **No-Project** | Dashboard chat ไม่ผูกโปรเจกต์ | สนทนาอย่างเดียว | ต้องเข้าโฟลเดอร์โปรเจกต์ก่อนสั่ง swarm |
| **Swarm Worker** | `SANTA_SWARM=1` (เปิดโดย `dagRunner`) | ข้าม (คงกฎความปลอดภัยและวินัยการตรวจสอบของ worker) | worktree / scratch ของงานนั้น |
| **Escape Hatch** | มีไฟล์ `~/.santawork/boss-mode-off` | ข้ามทั้ง 5 harness | ไม่จำกัดนโยบาย |
