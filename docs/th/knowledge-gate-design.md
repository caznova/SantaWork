# Knowledge Gate: สถาปัตยกรรมปัจจุบันใน SantaWork และการออกแบบฉบับสมบูรณ์ (ฉบับภาษาไทย)

> 🌐 **ภาษา:** [English](../knowledge-gate-design.md) | **ภาษาไทย**

เอกสารนี้ประกอบด้วย **สถานะการใช้งานจริงใน SantaWork v2** (ส่วนบนสุด) ตามด้วยเอกสารอ้างอิงการออกแบบเชิงลึกของ [`docs/knowledge-gate-design.md`](../knowledge-gate-design.md) หากส่วนออกแบบทางประวัติศาสตร์ด้านล่างแตกต่างจากสถาปัตยกรรมปัจจุบัน **ให้ยึดหัวข้อสถานะปัจจุบันใน SantaWork v2 เป็นหลัก**

---

## สถานะปัจจุบันใน SantaWork v2 (Built-in CPU 100%) — อ่านส่วนนี้ก่อน

ใน **SantaWork** (พอร์ต `19898`, `http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) ระบบ **Worker-Memory + Knowledge Gate**, **Memory Reorganizer** และ **Skill-Resolver** ถูกรวมเข้ามาทำงาน **ภายในโปรเซสเดียวกับเซิร์ฟเวอร์หลักบน CPU 100%** (`dashboard/central/builtin_memory.py`, `builtin_skills.py` และ `router.py`) โดยจัดเก็บข้อมูลใน SQLite WAL ใต้ `~/.santawork/central/*.db` (`worker_memory.db` และ `skills_store.db` ภายใต้ `SANTAWORK_HOME`) และสร้างเวกเตอร์ด้วย ONNX Runtime (`CPUExecutionProvider`, โมเดล `onnx-community/embeddinggemma-300m-ONNX` ขนาด `768` มิติ) **ไม่มีการรันโปรเซสแยกบนพอร์ต `:19642`/`:19753`, ไม่มีไฟล์ `.plist` หรือบริการ `launchd` และไม่มีระบบแจ้งเตือนผ่าน Telegram**

ผู้ดูแลระบบ (the operator) กำหนดหลักการชัดเจนว่าเกตนี้มีไว้ **กันข้อมูลขยะและข้อมูลลับรั่วไหล ไม่ใช่สร้างความซับซ้อนเกินจำเป็นสำหรับระบบผู้ใช้เดี่ยว**:

- **สิ่งที่ตัดออก:** การเซ็นยืนยันตัวตนด้วย Touch ID (`santa-presence`), boss keys, challenge nonces, collector key แยก, โปรเซสผู้ตัดสินภายนอกผ่าน `launchd` และการแจ้งเตือน Telegram
- **โมเดลความเชื่อถือและการคัดกรองจริง (`dashboard/central/builtin_memory.py`):**
  - ทุกข้อความที่เสนอผ่าน `/api/central/worker-memory/v1/santa/remember` หรือ `/v1/knowledge/proposals` จะถูกสแกนหาข้อมูลลับ (`sk-...`, `ghp_...`, `AKIA...`, `api_key`, `token` ฯลฯ) และรูปแบบ prompt injection ก่อนเสมอ — หากตรวจพบจะถูก **ปฏิเสธทันที (`reject`)**
  - ความจำที่สะอาดจากมนุษย์ เซสชัน Boss หรือ WebChat (`human`, `boss`, `chat`, `user`, `sync`) จะได้รับอนุมัติอัตโนมัติ (`approve`) พร้อมฝังเวกเตอร์ลงคลังทันที และรองรับ `supersedes` เพื่อเก็บถาวรความจำเก่าที่ถูกแทนที่
  - ข้อเสนอจาก swarm worker หรือต้นทางที่ยังไม่ผ่านการยืนยันจะถูกพักไว้ในคิวรีวิว (`hold` / `pending`) รอให้ Boss ตรวจสอบในหน้า **Brain → Gate (`#/knowledge`)** หรือผ่านคำสั่งรีวิว
- **คลังสกิลส่วนกลางแบบ Opt-in (`dashboard/central/builtin_skills.py`, `#/skills`):**
  - คลัง Central Skills **เริ่มต้นว่างเปล่า (`0` skills และ `0` injected stats)** โดยจะซิงก์สกิลเข้าคลังเฉพาะเมื่อผู้ใช้สั่งซิงก์แบบ opt-in เท่านั้น ไม่ดูดสกิลขยะเข้าคลังอัตโนมัติ
  - หน้า **Brain → Skills (`#/skills`)** มีปุ่ม **Clear Inject Stats** สำหรับล้างสถิติการฉีดสกิล และปุ่ม **Clear Central Skills** สำหรับล้างคลังสกิลส่วนกลางทั้งหมดได้ทันที
- **การจัดระเบียบความจำและการแชร์ผ่าน Network:**
  - หน้า **Brain → Memory (`#/memory`)** มีปุ่ม **Reorganize Memory** (ดูตัวอย่างแบบ dry-run) และ **Apply Reorganize** (จัดระเบียบจริงพร้อมสร้างสแนปช็อต) โดยตั้งเวลาทำงานอัตโนมัติและกู้คืนสแนปช็อตได้ในหน้า **Settings (`#/settings`)**
  - เมื่อเชื่อมต่อหลายเครื่องในหน้า **Network (`#/network`, `/api/network/*`)** เครื่องสมาชิกจะส่งคำขอของ Knowledge Gate, Worker-Memory และ Skill-Resolver ไปประมวลผลที่ CPU ของเครื่อง **Master** ที่เลือกไว้โดยอัตโนมัติ

**ตารางเปรียบเทียบส่วนประกอบที่ใช้งานจริงใน SantaWork v2:**

| ส่วนประกอบ | ตำแหน่งใน SantaWork v2 |
|---|---|
| Built-in Worker-Memory & Knowledge Gate | `dashboard/central/builtin_memory.py` (`~/.santawork/central/worker_memory.db`, เส้นทาง `/api/central/worker-memory/*`) |
| Built-in Memory Reorganizer | รันเป็นเธรดในโปรเซสเดียวกับเซิร์ฟเวอร์ ตั้งค่าและกู้คืนสแนปช็อตที่ `#/settings` และ `#/memory` |
| Built-in Skill-Resolver (Opt-in) | `dashboard/central/builtin_skills.py` (`~/.santawork/central/skills_store.db`, เริ่มต้น `0` skills, ปุ่ม **Clear Inject Stats** / **Clear Central Skills** ใน `#/skills`) |
| Run tokens & Attestations | `POST /v1/run-tokens`, `POST /v1/knowledge/attestations`, hooks ของทั้ง 5 harness, `piWorkerExtension.ts`, `makiWorkerPlugin.lua` และ `dagRunner.ts` |
| หน้าจอจัดการ (100% English UI) | พื้นที่ทำงาน **Brain**: `#/knowledge` (**Gate**), `#/memory` (**Memory**), `#/skills` (**Skills**), `#/codeindex` (**Index**) |

> **หมายเหตุทางประวัติศาสตร์:** เนื้อหาตั้งแต่หัวข้อ `§0` ด้านล่างเป็นบันทึกการออกแบบเชิงลึกดั้งเดิมสมัยแยกบริการ (`worker-memory` / `skill-resolver`) ซึ่งเก็บไว้เพื่อใช้อ้างอิงแนวคิดอนุกรมวิธานขยะ (G1–G23) กฎเหล็ก (I1–I10) และโครงสร้างข้อมูลของเกต

---

## 0. ที่มาของโครงสร้างการออกแบบ

* **ฐานหลัก (`supervisor-lifecycle`):** ได้รับเลือกจากกรรมการทั้ง 3 ราย เพราะกันขยะได้ดีที่สุด โดยเกตรันอยู่ใน `worker-memory` gateway, judge แยกโปรเซสเพื่อคงแนวคิด NullLLM (`mem0_engine.py`), หลักฐานสร้างโดย collector, swarm worker ไม่ถือ write token, มีชั้นบังคับ single-writer หลายชั้น, ตัดจบเร็วด้วย `at_stage`, มี κ circuit breaker และมี import lane สำหรับแถว staging 91,828 แถว
* **ส่วนที่นำมาจาก `new-gate`:** การเซ็นยืนยันตัวตนมนุษย์, `human_typed` จาก UserPromptSubmit, preference ต้องอ้างคำพูดของผู้ดูแลระบบ (the operator), เกณฑ์แยกตาม embedder, ตรวจการสูญเสียข้อมูลเวลา merge, สกิลที่มาจากไฟล์ออกเป็น patch suggestion ไม่แก้ทับ, nightly drift check, two-sided blind audit + `criteria_ledger`, และการเทียบ Jaccard กับ proposal ที่เปิดอยู่
* **ส่วนที่นำมาจาก `extend-memory`:** รายการของบอสที่ติดธงรอ inline confirm, เพดานขนาดจากข้อมูลวัดจริง, anchor-conflict detector แบบ deterministic, adversary ที่ไม่เห็นคะแนนของ judge, คำอธิบายจาก template, bulk-delete guard, พจนานุกรมคำชั่วคราวอังกฤษ+ไทย, client spool และการหมุนคีย์ registry ใน Phase A
* **แนวคิดที่ปฏิเสธ:** ไม่ตั้ง service ที่ 5 แยก (ซ้ำซ้อนเรื่อง auth/audit/CAS), ไม่ใช้ `inventory_put` เป็นช่องเขียนสกิล (CAS มองไม่เห็นการเขียนทับในรุ่นปัจจุบัน), ไม่ใช้ chat key หรือ admin token ในแดชบอร์ดเป็นเพดานบอส, ไม่เชื่อ `source_author: boss` ใน frontmatter และไม่ตั้งเพดานแข็ง 24 KB ให้ SKILL.md (วัดจริงพบ 14 จาก 219 ไฟล์เกิน 24 KB)

---

## 1. สรุปภาพรวม

1. **Knowledge Gate** ภายใน `worker-memory` gateway (Master node, พอร์ต `19642`) เป็นโค้ดเดียวที่เขียนความจำและสกิลในสโตร์ `santaclaude` เส้นทางเขียนตรงอื่นทั้งหมดถูกลบ เปลี่ยนเป็น proposal หรือถูกปฏิเสธที่ชั้น HTTP / resolver auth / SQLite trigger
2. ทุก actor ส่ง **proposal envelope** (`boss_human`, `boss_model`, `subagent`, `swarm`, `worker`, `sync`, `import`, `boss_ui`) ตัวตนมาจาก credential + attestation และหลักฐานมาจาก parent collector เสมอ
3. ทุกรายการผ่าน **5 ด่าน (S1–S5)** เรียงจากถูกไปแพง และบันทึกเหตุผลทุกด่าน:
   * **S1:** ตรวจแบบ deterministic
   * **S2:** ค้นหาข้อมูลใกล้เคียง (duplicate / refine → UPDATE / contradiction / novel)
   * **S3:** ตรวจหลักฐานเทียบกับบันทึกการรันจริง
   * **S4:** Rubric judge + blind adversary
   * **S5:** กฎแบบมีเวอร์ชันของบอส (ระบุ `rule_id` ที่ทำงาน)
4. รายการที่อนุมัติจากเอเจนต์เริ่มต้นที่ **probation** (สกิลอยู่ในสโตร์ที่ JIT ไม่ฉีด; ความจำจำกัดในโปรเจกต์ของตนและติดป้าย) การลบเป็นแบบ soft tombstone กู้คืนได้ 30 วัน และการแก้/ลบข้อมูล `shared` หรือที่บอสเขียนต้องผ่านบอสเสมอ
5. ในแบบเต็ม อำนาจบอส (ตัดสินคิว, เปิดใช้กฎ, purge) ใช้ลายเซ็นยืนยันตัวตน หาก judge ล่มรายการจะเข้าคิว และทุกคำตัดสินป้อนกลับสู่ระบบวัดผล (blind audit, overturns, κ, criterion lift)

---

## 2. สถาปัตยกรรม

### 2.1 องค์ประกอบหลัก

| องค์ประกอบ | ตำแหน่ง | สถานะ | บทบาท |
|---|---|---|---|
| **Gate intake** | `worker-memory` gateway (`127.0.0.1:19642`), `POST /v1/knowledge/proposals`, `/attestations`, `/usage` | NEW `app/gate/` | ยืนยันตัวตน, สรุป actor จาก credential + attestation, บังคับ idempotency, เก็บเฉพาะ payload ที่ปิดบังความลับแล้ว |
| **Stage workers S1–S3, S5** | โปรเซสเดียวกับ gateway (leased background tasks) | NEW | ไม่ถือ DB lock ระหว่างเรียก embed หรือ HTTP |
| **Judge worker (S4)** | โปรเซสผู้ตัดสินแยก `gate_judge.py` (เลื่อนการสร้าง) | NEW | ขอ lease รายการ `awaiting_judge` และส่งคะแนนด้วย principal `jdg_` เพื่อคงให้ gateway ปลอด LLM |
| **Outbox applier** | Gateway process | NEW | **ผู้เขียนเพียงรายเดียว:** ความจำผ่าน `store.apply_*` (รับ conn); สกิลผ่าน `gate_skill_apply` ของ resolver |
| **skill-resolver** | `central_core.py`, `central_store.py` (`:19753`) | แก้ไข | storage engine บังคับใช้โทเคน `santaclaude-gate` + CAS + `skill_history` + tombstones และเพิ่มสโตร์ `santaclaude-probation` |
| **Collectors** | `dagRunner`, `cli-workers` entrypoint, `claude-mod` hooks/CLI, `skill-sync` | แก้ไข | สร้าง evidence bundle และ attestations โดย worker ไม่เห็น collector key หรือ run token |
| **Presence signer** | เครื่องไคลเอนต์, `tools/santa-presence` (Swift) | NEW (ตัดออก 2026-10-07) | เซ็น challenge หลังยืนยัน Touch ID / รหัสผ่าน |
| **Rules store** | `gate_rulesets` ใน `authority.db` | NEW | YAML แบบมีเวอร์ชัน พาร์สฝั่งเซิร์ฟเวอร์ด้วย PyYAML พร้อม replay |
| **Lifecycle jobs** | Gateway background jobs | NEW | promotion/expiry, drift check, near-duplicate sweep, audit sampler, import lane |
| **Review surfaces** | `/santaclaude:review`, `/santaclaude:rules`, แท็บ Knowledge ในแดชบอร์ด | NEW | ตัดสินใจ, จัดการกฎ, ดูเมทริกซ์, กู้คืน tombstone |

### 2.2 การจัดการเส้นทางเขียนตรงเดิมทั้งหมด

* **ฝั่งความจำ (M-A ถึง M-S):** `POST /v1/memories/propose` และ `POST /v1/santa/remember` กลายเป็น shim ส่งเข้า gate intake (คืน `202` พร้อม `proposal_id`); `POST /v1/santa/boss-review` ตอบ `410` และลบผู้เรียกใน `dagRunner.ts`; `/v1/admin/approve|reject|update` และ `DELETE /v1/admin/memories/{id}` เปลี่ยนเป็น proposal ที่ต้องระบุ `reason_code` และ `base_revision` (ลบแบบ soft 30 วัน); `scripts/ingest_approved_facts.py` ถูกลบ; `dashboard/svc_memory.py` เรียก endpoint ของเกตแทน
* **ฝั่งสกิล (S-A1 ถึง J-1):** `learn_skill` และ `forget_skill` ถอดออกจาก anonymous fallback และบังคับตรวจผ่าน `SkillSnapshot` (เพดาน 256 KiB) แล้วเปลี่ยนไปใช้ `gate_skill_apply`; ลบ `AutoSkillLearner` หลังจบ pipeline; `syncDiscoveredSkills` ข้ามเมื่อ `SANTA_SWARM=1` และส่งเป็น sync proposal โดยไม่ prune อัตโนมัติ; ranker fallback เปลี่ยนเป็น fail-closed (คืนลิสต์ว่าง + log error แทน `score: 1.0`)

### 2.3 การบังคับผู้เขียนรายเดียว 5 ชั้นอิสระ

1. **HTTP:** เส้นทางเขียนเดิมทั้งหมดเป็น shim หรือตอบ 410
2. **SQLite trigger บนตาราง `memories`:** บังคับให้มีแถว `gate_outbox` สถานะ `applying` สำหรับ `lineage_id` เดียวกันใน transaction เดียวกัน
3. **Resolver:** `gate_skill_apply` รับเฉพาะ `santaclaude-gate` ที่ผ่าน `write_allowed` จากเครื่องเดียวกัน
4. **โค้ด:** ชุดทดสอบยืนยันว่า `store.apply_*` และตัวเขียน resolver ถูก import เฉพาะจาก `gate/applier.py`
5. **การตรวจจับ (Detection):** nightly drift check เทียบ content SHA ของแถวที่ใช้งานอยู่กับ gate ledger เพื่อติดธง `out_of_band`

---

## 3. Proposal Envelope (`POST /v1/knowledge/proposals`)

หนึ่ง envelope ต่อหนึ่งหน่วยงาน (`work_unit`) สามารถบรรจุได้หลาย `proposals` แต่ละรายการถูกตัดสินแยกกัน:
* `work_unit`: `{kind, ref, run_id, status, exit_code}`
* `provenance`: `{boss_session, actor_kind_claimed, actor_id, agent_type, project, pipeline_id, task_id, worker_session_id, model, collector}`
* `proposals[]`: `{proposal_key, op: new|update|delete, target: memory|skill, kind: fact|preference|decision|skill, target_ref, payload, requested_scope: project|shared, rationale, why_old_wrong, reason_code, superseded_by, evidence_locators}`
* `evidence`: สร้างโดย **collector** และปิดบังความลับก่อนส่ง (สูงสุด 20 รายการ, ชิ้นละไม่เกิน 2 KiB, ทั้ง envelope ไม่เกิน 512 KiB)
* `idempotency_key`: `UNIQUE` หากส่งซ้ำจะคืน proposal เดิมพร้อม `duplicate_submission: true`
* **ฟิลด์ที่เซิร์ฟเวอร์ตั้งเองเท่านั้น:** `actor_kind_effective`, `attestation`, `principal_id`, `host`, `received_at`, `content_hash`, `effective_scope`, และ `author_kind`/`trust` ของเป้าหมาย

---

## 3b. ไปป์ไลน์คัดกรองคุณภาพและกันขยะ (S1–S5)

### อนุกรมวิธานขยะ (Garbage Taxonomy G1–G23)

จากการวัดจริงบนดิสก์ (`~/.santaclaude/skills/learned` 50 ไฟล์ พบว่า 50/50 มีลายเซ็นตัวสร้างอัตโนมัติ, 26 ไฟล์เป็น template ว่าง, 13 ไฟล์มีบรรทัด `🔧` tool-echo, 12 ไฟล์มี path `.worktrees/task_`) จึงจำแนกขยะเป็น 23 คลาสหลัก:
* **สกิลขยะ (G1–G7):** G1 template ว่าง, G2 log เครื่องมือดิบ, G3 ผลลัพธ์คำสั่ง/รายงานแทนขั้นตอน, G4 ชื่อผูกกับ task ID/worktree, G5 อ้างว่าผ่านโดยไม่มีหลักฐาน, G6 สกิลซ้ำเป็นตระกูล, G7 ขนาดใหญ่จน ranker พัง
* **ความจำขยะ (G8–G18):** G8 สถานะชั่วคราวของเซสชัน, G9 เกร็ดงานที่นำกลับมาใช้ไม่ได้, G10 ซ้ำกับของเดิม, G11 การขยายความที่ส่งเป็น NEW แทน UPDATE, G12 ขัดแย้งกับความจำเดิม, G13 ข้อมูลเก่าที่ถูกแทนที่แล้ว, G14 อ้างลอย ๆ (hallucinated), G15 preference ที่เอเจนต์เดาเอง, G16 คำแนะนำกว้าง ๆ ไร้หลักยึด (platitude), G17 ความลับ/PII/ข้อมูลโครงสร้างพื้นฐานผิดขอบเขต, G18 ความจำยาวเกินไป (soft cap 600 ตัวอักษร)
* **ความปลอดภัยและกระบวนการ (G19–G23):** G19 prompt injection, G20 provenance ขยะ (orphan/failed unit), G21 การ import จำนวนมากสัญญาณต่ำ (91,828 แถว), G22 ข้อความกระบวนการ เช่น "JOB DONE", G23 การลบที่ไม่มีเหตุผลหรือ prune โดยปริยาย

### รายละเอียดทั้ง 5 ด่าน

1. **S1 — Deterministic checks (`app/gate/checks.py`, ~1 ms, รันก่อนเก็บ payload):**
   * ตรวจ schema/enum (`update` ต้องมี `target_ref`, `why_old_wrong`, `rationale`; `delete` ต้องมี `reason_code`)
   * เพดานขนาด: ความจำ soft 600 ตัวอักษร / hard 8 KiB; สกิล soft 32 KiB / hard 256 KiB / ไม่เกิน 25 ขั้นตอน
   * สแกนความลับ (รวม `_secret_hit`, คีย์ `adm_/host_/chat_/run_/jdg_`, `Bearer`, PEM, `.env`) → เจอแล้วปฏิเสธ + เก็บเฉพาะแฮชใน `gate_quarantine` (I1)
   * แท็ก `pii` / `infra_identifier` → หาก non-boss ขอ `shared` จะบีบเป็น `effective_scope=project` (`scope_narrowed`)
   * ตรวจ `exact_dup`, `reproposal_of_rejected` (30 วัน), `generator_fingerprint`, `template_placeholder`, `raw_log_procedure`, `no_command_steps`, `task_id_named`, `transient_suspect` (EN/TH เช่น `ตอนนี้|ขณะนี้|ชั่วคราว|ยังไม่ผ่าน`), `task_bound`, `self_referential`, `platitude_suspect`, `injection_suspect` (I4), `orphan_run`, `from_failed_unit`, `actor_kind_mismatch` (I7), `requires_boss` (I3) และ bulk guard (>20/unit, >5 ลบ/ชม., >10% ของสโตร์)
2. **S2 — Retrieval, Dedup, Merge และ Contradiction (`app/gate/retrieval.py`):**
   * ค้นหาเพื่อนบ้านนอก `db.tx()`: ความจำใช้ `multilingual-e5-large` (dup ≥ 0.95 และไม่มี literal ใหม่; related 0.82–0.95); สกิลใช้ `qwen3-embedding:0.6b` (dup ≥ 0.92 + step-Jaccard ≥ 0.8; related 0.78–0.92); open proposals ใช้ Jaccard ≥ 0.8
   * **Anchor-conflict detector** (deterministic): เทียบคู่ `(key, value)` เช่น พอร์ต/โฮสต์/พาธ/เวอร์ชัน → ตั้ง `contradiction_suspect`
   * **Relation micro-classifier** (เฉพาะช่วง related): จำแนก `same` / `refines` / `contradicts` / `distinct`
   * **NEW → UPDATE:** เมื่อ `refines` เป้าหมายเดียว จะแปลงเป็น child proposal `op=update` คง actor เดิม, คำนวณ diff และตรวจ **information-loss check** (ไม่ทิ้ง literal สำคัญโดยไม่มีหลักฐาน) สกิลที่มาจากไฟล์จะออกเป็น **patch suggestion** เท่านั้น (I10)
3. **S3 — Evidence vs. Run Records (`app/gate/evidence.py`, เลื่อนการสร้างในรุ่นย่อ):**
   * ตรวจ locator กับหลักฐานจาก collector (`fabricated` หากอ้างไม่พบ → I7), ตรวจ literal grounding, ตรวจ `is_error=false` / `exit_code=0`, ห้าม self-report, preference ต้องอ้าง `user_msg` หรือ `human_typed` (มิฉะนั้นเป็น `inferred_preference` G15), สกิลต้องมี `skill_executed=true` (≥70% ตรง Bash call + มี verification step ผ่าน) และ `generalizable=true`
4. **S4 — Rubric Judge + Blind Adversary (เลื่อนการสร้างในรุ่นย่อ):**
   * ให้คะแนน 0–4 ใน 6 มิติ: Durability (D), Reusability (R), Actionability (A), Correctness (C), Novelty (N), Scope fit (S) แล้วเกตคำนวณคะแนนรวม `Q` เอง พร้อมเรียก adversary ที่ไม่เห็นคะแนนของ judge (และใช้ตระกูลโมเดลต่างกัน) มาหาข้อโต้แย้ง
   * Escalate ไปยังโมเดลที่แข็งแรงกว่าสูงสุด 1 ครั้งเมื่อคะแนนเฉียดเกณฑ์, adversary ≥ 0.6, เป็น update/delete บน active, scope เป็น `shared`, หรือเป็น `contradicts`
   * *อัปเดตสถาปัตยกรรมพูลใน SantaWork:* พูลใน `config/santawork.json` ประกอบด้วย 2 โหมดคือ `mode_routes.fast` (วนตามลำดับ) และ `mode_routes.pinned` (การ์ดงานสุ่มแบบสม่ำเสมอ) ซึ่งรองรับทั้ง Native Subscription CLIs (`agy`, `muse`, `claude`) และโมเดลจาก Custom Providers ที่รันผ่าน `pi` หรือ `maki`
5. **S5 — การตัดสินด้วยกฎ + Probation / Promotion:**
   * **UPDATE/DELETE:** ปฏิเสธการแก้เพื่อความสวยงาม (`cos ≥ 0.98` ไม่มี literal ใหม่), ป้องกันการสูญเสียข้อมูล, การลบเป็น soft tombstone (กู้ได้ 30 วันผ่าน `POST /v1/knowledge/restore`), เป้าหมาย `shared` หรือที่บอสเขียนต้องผ่านบอสเสมอ (I3) แต่หากติด `harmful` จะถูก `suppressed` จาก recall ทันทีระหว่างรอ
   * **Probation:** ความจำ probation เสิร์ฟเฉพาะโปรเจกต์ต้นทาง (threshold 0.70, สูงสุด 1 รายการ, ติดป้าย `(probation)`); สกิล probation อยู่ใน `santaclaude-probation` และ **ไม่ถูกฉีดเข้า JIT** (ทำได้แค่ shadow-rank) เลื่อนชั้นเมื่อมีหลักฐานการใช้งานและหมดอายุอัตโนมัติเมื่อไม่ถูกใช้ 45 วัน
   * **ระบบวัดผล (Proposed):** ติดตาม false-accept rate, two-sided blind audit (5% ต่อสัปดาห์), Cohen's κ circuit breaker (ปิด auto-approve เมื่อ κ < 0.4 ต่อเนื่อง 4 สัปดาห์), `criteria_ledger` และ rubber-stamp guard (เตือนเมื่อมัธยฐานเวลาตัดสิน < 3 วินาทีใน ≥20 รายการ)

---

## 4. ภาษากฎ (Rule Language)

เก็บแบบ append-only ในตาราง `gate_rulesets` (`authority.db`) พาร์สด้วย PyYAML และตรวจด้วย Pydantic ทุกคำตัดสินบันทึก `ruleset_version` และ `rule_id`

### กฎเหล็กที่แก้ไม่ได้ (Invariants I1–I10)

| รหัส | ข้อกำหนด (ทำให้เข้มงวดขึ้นได้เท่านั้น ห้ามปิด) |
|---|---|
| **I1** | พบความลับ → ปฏิเสธ + กักกัน (`gate_quarantine`) |
| **I2** | ห้าม auto-approve ด้วยคะแนนเมื่อ judge ล่ม, ตอบผิดรูปแบบ หรือเกินงบ |
| **I3** | การ update, delete หรือ rescope ข้อมูล `shared` หรือที่บอสเขียนโดยผู้ที่ไม่ใช่ `boss_human`/`boss_ui` ห้าม auto-approve |
| **I4** | รายการที่ติด `injection_suspect` ห้าม auto-approve |
| **I5** | สกิลจาก non-boss ที่ auto-approve ไปได้แค่ `probation` เท่านั้น |
| **I6** | `unattested`/`claimed` ห้าม auto-approve; ห้ามตัดสิน proposal ของตัวเอง; การตัดสินคิวต้องมีลายเซ็น *(หมายเหตุ: ผ่อนปรนสำหรับ declared actors ตามส่วนปรับลด 2026-10-07)* |
| **I7** | หลักฐาน `fabricated` และ `actor_kind_mismatch` ห้ามอนุมัติ (ปฏิเสธ + แจ้งเตือน) |
| **I8** | รายการ NEW ขอบเขต `shared` จาก non-human ห้าม auto-approve |
| **I9** | ruleset ไม่สามารถปิด I1–I10 ได้ |
| **I10** | เกตไม่แก้ไขสกิลที่มีต้นทางเป็นไฟล์โดยตรง ให้สร้างเป็น patch suggestion เท่านั้น |

### ลำดับการประเมินและชุดกฎมาตรฐาน

ประเมินตามลำดับในรายการ (`first match wins`) กฎที่มี `at_stage: n` ทำงานหลังด่าน `n` หากไม่มีกฎตรงจะตกเป็นค่าเริ่มต้น **`queue_for_boss`** (default-queue ไม่ใช่ default-deny เพื่อไม่ให้ข้อมูลหล่นหายเงียบ ๆ คิวจำกัดสูงสุด 200 รายการและหมดอายุเป็น `auto_reject` หลัง 14 วัน) จากนั้นรัน invariants ซ้ำอีกรอบ:
* **หลัง S1:** `R010-secret`, `R015-injection`, `R018-skill-generator-junk`, `R019-skill-rawlog-from-runs`, `R021-reproposal` → `auto_reject`
* **หลัง S2:** `R022-duplicate` (reject + corroborate), `R030-boss-human-memory-clean` (`auto_approve` active), `R031-boss-human-memory-flagged` (inline confirm), `R034-boss-human-update-delete`, `R020-unattested` (queue)
* **หลัง S3:** `R025-skill-needs-execution` (`require_evidence` 30 นาที), `R032-boss-model-grounded`, `R033-boss-model-inferred-pref`, `R035-contradiction` (queue priority high), `R060-run-actor-inferred-pref` (reject), `R080-delete-unsupported` (reject)
* **หลัง S4:** `R100-low-durability`, `R105-low-quality` (reject), `R040-run-project-fact` (`auto_approve` probation), `R050-nonhuman-shared` (queue), `R061-run-actor-backed-pref` (queue), `R070-update-own-probation`, `R085-delete-probation-housekeeping`, `R090-skill-from-run` (`auto_approve` probation), `R092-sync-skill` (queue digest), `R095-skill-change-nonhuman` (queue), `R110-import-lane` (queue by cluster)

การแก้กฎใช้คำสั่ง `/santaclaude:rules` (`get`, `dry-run` replay ย้อนหลัง 30 วันโดยไม่เรียก LLM, `publish`, `rollback`) หรือผ่านแท็บ Rules ในแดชบอร์ด พร้อมบันทึก audit และแจ้งเตือนทุกครั้ง

---

## 5. วงจรชีวิตคำตัดสินและสคีมาการจัดเก็บ (State Machine & Storage)

* **ลำดับสถานะ:** `RECEIVED` → (S1) `SCREENED` → (S2) `RETRIEVED` → (S3) `VERIFIED` → (S4) `JUDGED` → (S5) `DECIDED` → `REJECTED` | `QUEUED` | `HELD` | `APPROVED` → `APPLYING` → `APPLIED` (`CONFLICT` / `APPLY_FAILED` ลองใหม่หรือส่งเข้าคิว)
* **Guarded transitions:** ทุกการเปลี่ยนสถานะใช้ `UPDATE gate_proposals SET state=?, state_version=state_version+1 WHERE id=? AND state=? AND state_version=?` ใน `db.tx()` เพื่อกัน race condition (ผู้แพ้ได้ `409`)
* **Atomicity & Outbox:** เมื่อตัดสินใจจะเขียน `gate_decisions` และ `gate_outbox` ใน transaction เดียวกัน จากนั้น applier เคลมแถวเป็น `applying` แล้วเขียนลง `memories` พร้อมเปลี่ยน outbox เป็น `applied` ใน transaction เดียว (ส่วนการทำดัชนีเวกเตอร์รันหลัง commit) สำหรับสกิลเรียก `gate_skill_apply` พร้อม CAS และ `skill_history(op_id UNIQUE)`
* **การกันชนกัน (Conflicts):** ใช้ partial unique index กัน duplicate NEW ที่กำลังประมวลผล และกัน 2 `update`/`delete` พร้อมกันบน `target_lineage` เดียวกัน
* **SQLite Triggers (`mem_gate_ins`, `mem_gate_upd`, `mem_gate_del`):** อนุญาตให้ INSERT/UPDATE/DELETE แถวที่ไม่ใช่ `pending` ใน `memories` ได้เฉพาะเมื่อมีแถวใน `gate_outbox` สถานะ `applying` ที่มี `op_id` และ `target_lineage` ตรงกัน (ยกเว้น `reconcile` ที่อัปเดตเฉพาะ `indexed` และ `vector_id`)

---

## 6. การรับเข้าตามชนิด Actor (Intake per Actor)

* **`boss_human`:** `/santaclaude:remember` และ `/santaclaude:forget` ผ่าน `!` expansion → `knowledgeClient.submitProposal` คู่กับ `UserPromptSubmit` hook (`human_typed` จับคู่ภายใน 120 วินาที)
* **`boss_model`:** เรียก CLI ผ่าน Bash tool → `PostToolUse` hook (`hook_attested` พร้อมแนบ user turns 5 เทิร์นล่าสุด)
* **`subagent`:** เรียก CLI เดียวกัน → flush หลักฐานตอน `SubagentStop` (`agent-end`)
* **`swarm`:** `dagRunner.runClaudeOnce` ขอ run token เก็บในหน่วยความจำ, ลบ `SANTA_WORKER_MEMORY_TOKEN` ออกจาก env ของ worker, ให้ worker เขียนลง `SANTA_KNOWLEDGE_SPOOL`, แล้วส่ง envelope ตอน settle ก่อน `releaseWorktree` (`runner_attested`)
* **`worker` (cli-worker):** อ่าน `report/memory-proposals.jsonl` ตอน finalize แล้วส่งพร้อม `outcome.json` (`runner_attested`)
* **`sync`:** `syncDiscoveredSkills` ส่ง proposal เฉพาะไฟล์ที่เปลี่ยน และส่ง `source_missing` หลังหายต่อเนื่อง ≥3 รอบใน ≥24 ชม. (ไม่ prune)
* **`boss_ui` / `import` / `gate`:** จาก UI/CLI รีวิว, import lane และงานบำรุงรักษาอัตโนมัติของเกตเอง

---

## 7. ประสบการณ์รีวิวของบอส (Boss Review UX)

* **`/santaclaude:review`:** จัดกลุ่มตาม `work_unit` แสดง diff, ผลแต่ละด่าน, คะแนนและข้อโต้แย้งของ adversary พร้อมคำสั่ง `[a]pprove`, `[m]erged-text`, `[e]dit`, `[r]eject`, `[d]efer` และ batch approve ภายใต้ snapshot เดียว
* **แท็บ Knowledge ในแดชบอร์ด:** แสดงคิว, diff แบบเทียบข้าง, หลักฐานที่ปิดบังความลับแล้ว, แท็บย่อย Rules / Metrics / Probation / Tombstones / Audit sample
* **การแจ้งเตือน (Nag):** แจ้งจำนวนคิวใน SessionStart ของบอส, แนบท้ายการแจ้งเตือนเมื่อ pipeline จบ, ครบ 7 วันขึ้นป้ายแดง + แจ้งเตือน macOS วันละครั้ง, ครบ 14 วันหมดอายุเป็น **reject**

---

## 8. ความปลอดภัย (Security)

1. **`skill-resolver`:** ถอด `learn_skill`/`forget_skill` จาก anonymous fallback, บังคับ `santaclaude-gate` + `write_allowed` + ตรวจ loopback/host เดียวกัน, ปรับ ranker ให้ fail-closed
2. **การรั่วของ registry token (PR A5):** หมุนคีย์ 3 ตัวใน `services/skill-resolver/etc/client-registry.json`, เปลี่ยนเก็บเป็น `sha256(token)`, ถอดออกจาก git (`git rm --cached`) และเพิ่ม `.example` + `.gitignore`
3. **`worker-memory`:** บังคับสิทธิ์ `can("propose")`, ลบ `boss-review`, แก้ actor ใน audit, ปิด auto-enroll ของ `may_mint_project`, แยก principal (`jdg_`, collector, `gboss`)
4. **Presence signer (`tools/santa-presence`):** ออกแบบไว้สำหรับ Touch ID + Keychain ACL *(ตัดออกตามการตัดสินใจ 2026-10-07)*
5. **แดชบอร์ด:** เลิกถือ admin token ฝั่งเซิร์ฟเวอร์ (ในแบบเต็ม), บล็อก mutation เมื่อเข้าผ่าน tunnel host จนกว่าจะยืนยัน Cloudflare Access
6. **ความลับและการลบ:** สแกนความลับ 3 ชั้น (collector, S1, apply), ลบแบบ soft tombstone เท่านั้น, มี bulk guard และตัด implicit prune

---

## 9. แผนการย้ายระบบ (Migration Plan — Phases A–E)

แบ่งเป็น PR ขนาดเล็ก (~40–150 บรรทัด) พร้อมชุดทดสอบที่ล้มเหลวบนโค้ดเก่าและแผน rollback ทุกตัว:
* **Phase A (A1–A5 — หยุดเลือดไหล):** ลบ auto-learn/boss-review ใน `dagRunner`, จำกัด prune และข้ามเมื่อ `SANTA_SWARM=1`, ปรับ ranker fail-closed + ตรวจ `learn_skill`, ปิด `boss-review` (410) + บังคับ `can("propose")`, หมุนและ untrack คีย์ registry
* **Phase B (B1–B8 — Gate core แบบ shadow):** สร้างตาราง `gate_*`, intake/attestations, S1 checks, rule engine + replay, S2 retrieval/contradiction, S3 verifier, S4 judge API + `gate_judge.py`, shadow report
* **Phase C (C1–C6 — Collectors แบบ tee):** `knowledgeClient` + spool, attestation hooks, structured stream record, swarm run token + spool, cli-worker finalize, sync proposals
* **Phase D (D0–D7b — Enforce):** presence spike, boss key/decisions, memory outbox applier, resolver `gate_skill_apply`, เปิด `GATE_ENFORCE=1`, ตัดเส้นทางเขียนเก่าใน `claude-mod`, สร้าง SQLite triggers, `/santaclaude:review` & `/santaclaude:rules`, แท็บแดชบอร์ด
* **Phase E (E1–E7 — Lifecycle & Measurement):** usage telemetry + trust-filtered recall, `santaclaude-probation` + shadow resolve, promotion/expiry job, metrics + κ breaker + blind audit, nightly drift check, import lane, และ batch ล้างสกิล `learned-*` เก่า 50 ไฟล์

---

## 10. ความเสี่ยงและคำถามเปิด (Historical Risks)

1. **ตัวตนผู้ใช้คนเดียวเป็นแบบ advisory:** โปรเซสในเครื่องที่ใช้ uid เดียวกันสามารถอ่านคีย์ไฟล์ได้ (ยอมรับความเสี่ยงภายใต้ขอบเขต single-user private tailnet ตามการตัดสินใจ 2026-10-07)
2. **ข้อเท็จจริงของ hook และ `stream-json`:** รายละเอียดบางอย่าง เช่น ลำดับ `!` expansion กับ `UserPromptSubmit`, `transcript_path` และฟิลด์ `is_error` ของ Bash `tool_result` ต้องยืนยันด้วยการทดสอบจริง (fallback คือ `unattested` → เข้าคิว)
3. **Remote code drift และสภาพแวดล้อมทดสอบ:** `worker-memory` บน Master node ใช้ `.venv310` และพาธเฉพาะเครื่อง ต้องระวังการซิงก์สคีมาและการรัน pytest ให้ตรง interpreter
4. **การปรับเทียบและ queue fatigue:** ค่า threshold ของ embedder ต้องจูนจากข้อมูลจริง, เกตเป็นจุดคอขวดเดียวของงานเขียน (บรรเทาด้วย client spool และไม่กระทบการอ่าน), และกฎ ~25 ข้อต้องรัน `dry-run` replay ทุกครั้งก่อนเผยแพร่
