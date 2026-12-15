# Agent Mail (Agent Bus) — ระบบจดหมายประสานงานระหว่างเครื่องใน SantaWork Network

> 🌐 **ภาษา:** [English](../agent-bus.md) | **ภาษาไทย**

> สถานะสถาปัตยกรรม SantaWork v2: เอกสารนี้อ้างอิงจาก [`docs/agent-bus.md`](../agent-bus.md) และซอร์สโค้ดจริงใน `dashboard/agent_bus.py`, `agent_bus_store.py`, `agent_watcher.py`, `svc_chat.py` และ `scripts/agent_bus_provision.py` โดยใน **SantaWork** เซิร์ฟเวอร์แดชบอร์ดทำงานบนพอร์ต `19898` (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) เก็บสถานะของ Agent Bus ทั้งหมดไว้ใต้ `~/.santawork/agent-bus/` (`SANTAWORK_HOME`) โดยรันเป็นเธรดเบื้องหลังภายในโปรเซสเซิร์ฟเวอร์เดียว (ไม่มีไฟล์ `.plist` หรือบริการ `launchd` แยก) สามารถจับคู่เครื่องในเครือข่ายอัตโนมัติผ่าน Invite Token ในหน้า **Network (`#/network`)** และเลือกการ์ดโมเดลสำหรับเปิดเซสชัน Boss ผ่านตัวเลือก **`Default Pinned`** ในหน้า **Runs → Agents & Mail (`#/agents`, `POST /api/pools/default-pinned`)**

เอกสารนี้สรุประดับการอิมพลีเมนต์ของโปรโตคอลจดหมาย การเปิดเซสชัน (spawn) การรวมจดหมายซ้ำ (coalescing) การส่งมอบเข้าเซสชันสด และการจัดการพาธโปรเจกต์ ส่วนที่ต่างจากสัญญาต้นฉบับระบุไว้ท้ายเอกสารในหัวข้อ **ความแตกต่างจากสัญญา (Deviations)**

---

## 1. ระบบนี้คืออะไร

คำสั่งงานข้ามเครื่องเรียกว่า **จดหมาย (letter)** บอสบนโหนด A ส่งคำขอไปที่ `host:master` แล้วแดชบอร์ดฝั่ง master จะเปิดเซสชันบอสใหม่ (dashboard chat ในโปรเจกต์ที่ระบุ) เพื่อทำงานด้วย swarm ของเครื่องนั้นเอง และส่ง `started` / `progress` / `done` กลับมา คำตอบจะถูกส่ง **เข้าไปใน** เซสชันผู้ส่งที่ยังมีชีวิตอยู่ (ปลุกเมื่อว่าง แทรกเมื่อกำลังทำงาน) พร้อมใบตอบรับ (`accepted → delivered → read`) และ peer events (จบเทิร์น หยุดทำงาน ฯลฯ) โดยไม่มีการรอแบบ synchronous

* **Post Office (PO)** รันอยู่ในโปรเซสเซิร์ฟเวอร์ SantaWork ของเครื่องที่ทำหน้าที่เป็นศูนย์กลาง (เช่น เครื่อง Master ใน **Network `#/network`**) ทุกเครื่องทำหน้าที่เป็น **ไคลเอนต์** ที่ใช้เส้นทางโค้ดเดียวกัน: ไคลเอนต์แดชบอร์ดท้องถิ่น → PO ผ่าน HTTP ด้วย host key
* ทุกองค์ประกอบรันเป็น daemon thread ภายในโปรเซสเซิร์ฟเวอร์ SantaWork เดียว (`dashboard/server.py` หรือแอป macOS Native `SantaWork.app` ที่ทำงานเบื้องหลังบนถาดเมนู) โดยไม่ใช้ไฟล์ `.plist` และไม่สร้างโปรเซสบริการแยกระดับระบบปฏิบัติการ
* **ค่าเริ่มต้นคือปิด bus:** หากไม่มี `~/.santawork/agent-bus/client.json`, ตั้ง `"enabled": false` หรือตั้ง env `SANTA_BUS=0` → `agent_bus.start()` จะคืน `None` ไม่สร้าง thread ไม่เปิด listener ไม่เขียนไฟล์ และ `/api/agents/*` จะตอบ `503 {"configured": false}` พฤติกรรมของ swarm runner, hooks, pools และ endpoint เดิมทั้งหมดไม่เปลี่ยนแปลง (บนเส้นทางร้อนของแชตเพิ่มเพียงการอ่าน tuple หนึ่งครั้งต่อ stream event, §7)

---

## 2. โมดูลหลัก

| ไฟล์ | บทบาท |
|---|---|
| `dashboard/agent_bus_store.py` | PO store: SQLite WAL, migrations, host-key auth, letters, coalescing, receipts, events, watches, spawn claims, caps, poll/catch-up (ไม่มี HTTP) |
| `dashboard/agent_bus.py` | Client runtime: config, durable outbox + flusher, cached reads, session directory, PO listeners, `Runtime`, `start()` |
| `dashboard/svc_agents.py` | HTTP adapter: `handle(method, path, query, body, headers, runtime=None) -> (code, dict)` สำหรับ `/api/agents/*` และ `/api/agents/po/*` |
| `dashboard/agent_watcher.py` | Mail watcher: การส่งเข้าเซสชันสด, กฎ spawn, receipts/peer notes, ไฟล์ hook สำหรับ CLI, spool ingest, pipeline re-prompt, stall watchdog |
| `dashboard/svc_chat.py` | พฤติกรรมเดิม เพิ่ม stream hook แบบ non-blocking `_bus_emit` และ keyword-only `_bus=` (§7) |
| `dashboard/server.py` | เราต์ `/api/agents/*` ไปยัง `svc_agents.handle` (POST ยังอยู่ใต้ `is_same_origin`); เรียก `agent_bus.start_background(events_db=DB_PATH, chat=svc_chat)` เฉพาะใน `run_server()` ผ่าน daemon bootstrap thread เพื่อไม่ให้ migration หรือ SQLite ที่ติดล็อกชะลอการเปิดพอร์ตแดชบอร์ด |
| `scripts/agent_bus_provision.py` | เครื่องมือ provision ผ่าน CLI (Python stdlib ล้วน รับคีย์ผ่าน STDIN เท่านั้น) |
| `dashboard/v2/static/tabs/mesh.js` (`#/network`) | หน้าจอ **Network** สำหรับสร้าง Invite Token จับคู่เครื่องเข้าสู่ระบบ Agent Mail + Central Services อัตโนมัติ และเลือกเครื่อง Master |

---

## 3. โครงสร้างเครือข่าย ไฟล์ และการตั้งค่า (Network Pairing / Provisioning)

* เซิร์ฟเวอร์แดชบอร์ด SantaWork ผูกพอร์ตเริ่มต้นกับ loopback (`127.0.0.1:19898`) ดังนั้นเครื่องที่รัน PO จึงสามารถเปิด listener เพิ่มตามรายการ `listen` ใน `po.json` (`ThreadingTCPServer` บน daemon thread แยก ให้บริการเฉพาะ `/api/agents/po/*` พาธอื่นตอบ 404 หาก bind ไม่สำเร็จจะเตือน + ตั้ง `extra_listeners[].bound = false` + ลองใหม่ทุก 60 วินาทีโดยไม่หน่วงการเริ่มเซิร์ฟเวอร์) หรือเชื่อมต่อผ่าน URL ที่ตั้งค่าไว้ในหน้า **Network (`#/network`, `/api/network/*`)**
* โฟลเดอร์ `~/.santawork/agent-bus/` (`$SANTAWORK_HOME/agent-bus`, สิทธิ์ `0700`, ไฟล์ข้างใน `0600`):

| ไฟล์ | โฮสต์ | เนื้อหา |
|---|---|---|
| `client.json` | ทุกเครื่อง | `{enabled, host, po_url, key, dashboard_url, accept_requests, projects_root, spawn_models?, spawn_effort?, cross_host_autoland?}` (`cross_host_autoland` ค่าเริ่มต้น `true`, ดู §6.6) |
| `po.json` | เครื่อง PO / Master | `{"listen": ["<ip>:<port>"], "db"?: path, "limits"?: {max_hop, max_spawns_per_thread, max_spawns_per_hour, claim_ttl, poll_max_timeout, offline_after, undelivered_after, events_keep_per_session, purge_settle_s, changes_keep_days, catchup_ttl}}` (ค่าเริ่มต้น `2, 3, 6, 120, 55, 90, 600, 200, 300, 30, 3600` ตาม `agent_bus_store.DEFAULT_CONFIG`) |
| `po-keys.json` | เครื่อง PO / Master | `{"hosts": {"peer": "<sha256(key)>", "master": "…"}}` — เก็บเฉพาะแฮช |
| `po.db` | เครื่อง PO / Master | ฐานข้อมูลหลักของ PO |
| `outbox.db` | ทุกเครื่อง | outbox ของไคลเอนต์ (เขียนแบบ FIFO), read cache, directory signatures |
| `watcher.db` | ทุกเครื่อง | ledger ของ watcher (§6) |
| `deliver/<sid>.json` | ทุกเครื่อง | delivery cache สำหรับเซสชัน CLI/desktop (§8) |
| `spool.jsonl` | ทุกเครื่อง | สปูลอีเวนต์จาก hook → watcher (§8) |

* **การจับคู่อัตโนมัติผ่าน SantaWork Network (`#/network` — แนะนำ):**
  1. เปิดหน้า **Network (`#/network`)** บนเครื่องแรก กำหนดที่อยู่ที่เครื่องอื่นเข้าถึงได้ แล้วกดสร้าง **Invite Token**
  2. บนเครื่องที่สอง เปิด `#/network` แล้วกรอก URL ของเครื่องแรกพร้อม Invite Token ระบบจะตั้งค่า Agent Mail (`~/.santawork/agent-bus/`) และการส่งต่อบริการส่วนกลางบน CPU ให้อัตโนมัติทันที (CLI รองรับทั้งคำสั่ง `network` และ alias `mesh`)
* **การตั้งค่าด้วยมือผ่าน CLI (Provisioning):** สร้างคีย์ด้วย `secrets.token_urlsafe(32)` และส่งผ่าน STDIN เท่านั้น (ห้ามใส่ใน argv, echo หรือ git):
  * `agent_bus_provision.py po-init --listen <ip:port>`
  * `agent_bus_provision.py po-add-host <host> < key`
  * `agent_bus_provision.py client-config --host <h> --po-url <u> --dashboard-url <d> [--projects-root ~/projects] < key`
  * `agent_bus_provision.py enable` / `disable`
  * ตัวอย่างปลายทางในเครื่อง: `po_url http://127.0.0.1:19898/api/agents/po`, `dashboard_url http://127.0.0.1:19898` (หรือ URL จากระบบ **Automatic Remote Tunnel** ใน `#/settings` เช่น Tailscale Funnel / Cloudflare Tunnel)
  * `agent_bus_provision.py join --host <h> --hub <ssh dest>` รองรับการสร้างคีย์ในโปรเซสและลงทะเบียนกับ hub ผ่าน SSH ทาง STDIN โดย PO จะโหลด `po-keys.json` ซ้ำแบบ hot-reload (`PostOffice._known_hosts`) โดยไม่ต้องรีสตาร์ตเซิร์ฟเวอร์
* **การยืนยันตัวตนของ PO:** ทุกคำขอ `/api/agents/po/*` ใช้ `Authorization: Bearer <host key>` โดย PO ระบุชื่อโฮสต์ผู้ส่งจากคีย์เอง (ไม่เชื่อค่าโฮสต์ที่ไคลเอนต์ส่งมา) เปรียบเทียบด้วย `hmac.compare_digest` และไม่เคย log หรือส่งคีย์กลับ (ไม่ผ่าน → `401`)

---

## 4. การจัดการ Path ของโปรเจกต์

จดหมายส่งเฉพาะ **ชื่อโปรเจกต์** เท่านั้น watcher ฝั่งรับจะแมปเป็น `<$HOME ของเครื่องรับ>/projects/<Project>` แบบไม่สนตัวพิมพ์เล็ก-ใหญ่ (ชื่อตรงตัวพิมพ์ชนะก่อน) ห้ามมี `/`, `\`, จุดนำหน้า `.` และ real path ต้องอยู่ใต้โฟลเดอร์ projects root โดยตรง (ปฏิเสธ symlink ที่ชี้ออกนอก root) หากไม่พบโปรเจกต์ → บันทึกใบตอบรับ `refused: project_unknown` และตอบ `failed` อัตโนมัติจาก `<host>/dashboard-human` (id ขึ้นต้น `sys-` ไม่ spawn อะไร) ส่วนท้าย prompt ของเซสชันที่เปิดใหม่จะระบุ `<$HOME ของเครื่องรับ>/work/<project>-work` (สร้างให้อัตโนมัติหากยังไม่มี) เป็นพื้นที่เดียวสำหรับไฟล์ชั่วคราว ห้ามวางไว้ใน code checkout

---

## 5. เส้นทาง API (Routes)

### ฝั่งไคลเอนต์ (`/api/agents/*`, ผู้เรียกภายในเครื่อง; POST ตรวจ same-origin)

| Route | รูปแบบข้อมูล |
|---|---|
| `GET status` | `{configured, enabled, host, po_host, po_reachable, outbox_depth, last_flush_error, last_flush_at, last_refused, backoff_s, is_post_office, extra_listeners: [{addr, bound, port, error, attempts}], accept_requests, dashboard_url, directory: {…}, watcher: {running, last_poll, online, opened_total, delivered_total, reprompts_total, catchups, spool_lines, pending_items, spawns_pending, spawns_deferred, dropped_chat_events, cursor, last_error, last_error_at}}` |
| `GET sessions?host=&role=&status=&state=&project=&q=&active=1&limit=200` | `{sessions: [...], stale}` เรียงตาม `last_seen` ล่าสุดก่อน; แต่ละแถวมี `state` (`busy`/`idle`/`waiting_on_user`/`ended`), `name`, `renamed_from[]`, `hop`, `spawn_kind`, `spawned_for_thread` |
| `GET session?address=` | ข้อมูลเซสชัน + `children`, `letters` และ `messages` (รายการเดียวกัน ล่าสุด 50 ฉบับ), `events`, `watching`, `watched_by` |
| `GET inbox?agent=<address\|host:<h>\|all-local>&unread=1&limit=` | `{messages, stale}` |
| `GET thread?thread=` | `{thread: summary, messages (เก่าสุดก่อน รวมจดหมายที่ยังค้างใน outbox ของเครื่องนี้เป็น receipt queued), events, spawns, stale}` |
| `GET threads?host=&project=&status=&limit=50` | `{threads: [summary…]}` ใหม่สุดก่อน |
| `GET events?session=\|thread=` / `GET receipts?thread=\|id=` | รายการ public events / receipts |
| `POST messages` | `{from_session_id?, from_name?, to, kind, subject?, text, project?, thread?, refs?, id?}` → `{id, thread, queued, accepted?, revision?, coalesced?, duplicate?, to, redirected_from}`; ตอบ `202 {queued: true}` เมื่อติดต่อ PO ไม่ได้ (ค้างใน outbox) ค่า `to` คือผู้รับสุดท้ายหลังผ่านกฎ redirect เมื่อผู้รับจบเซสชัน |
| `POST read` | `{ids: [...], revisions?: {id: observed revision}}` (หรือ `ids: [{id, revision}]`) → `{read, skipped}`; revision เก่าจะถูกข้ามด้วย `stale_revision` (§6.5) |
| `POST threads/continue` · `POST threads/close` (รองรับ `thread/…`) | `{thread}` → `{ok, thread: summary}` |
| `POST threads/reopen` (รองรับ `thread/reopen`) | `{thread, text?, note?}` → `{ok, thread: summary, id, letter}`; ใช้ได้เฉพาะเธรดสถานะ `recipient_gone` (PO ตอบ `409 recipient_live` หรือ `409 closed` หากไม่เข้าเงื่อนไข) ส่งในนาม `by: dashboard-human` หากไม่ใส่ `text` PO จะสร้าง digest อัตโนมัติ (§6.1) |
| `POST threads/purge` (รองรับ `thread/purge`) | `{threads: [id…] \| stale: true, dry_run?, protect?: [id…], min_age_hours?=12}` → `{purged, skipped, export_path, dry_run}`; สำหรับมนุษย์ (`by: dashboard-human`) ไม่เข้า outbox เพื่อไม่ให้ replay คำสั่งลบ (ถ้าติดต่อ PO ไม่ได้ตอบ `502 po_unreachable`, ดู §6.7) |
| `POST watch` · `POST unwatch` | `{address, as_session_id?}` → `{ok, subscriber, peer, watching}` |

**โครงสร้างข้อมูลสาธารณะ (normalized โดย `svc_agents`):**
* **message:** ฟิลด์จาก PO + `revision`, `body_rev` (§6.5), `updated_at`, `display` (เช่น `"updated 14x, last 2026-10-24 09:10"`), `changelog: [{at, kind, summary}]` (ล่าสุด 5 รายการ), `receipts: [{recipient, state, reason, at, offline_since, offline, opened_session}]` (`state` อยู่ใน `queued|accepted|held|delivered|read|refused`)
* **thread summary:** `status` อยู่ใน `requested|started|in_progress|blocked|done|failed|needs_human|waiting_for_human|recipient_gone|closed`, `revision`/`display`/`updated_at` ของจดหมายล่าสุด, `receipt_state` (สถานะที่คืบหน้าน้อยที่สุดของจดหมายล่าสุด), `offline_since`, `spawns`, `spawn_budget`, `opened_session`, `count`, `unread`, `requester`, `ended_parties`, `recipient_gone`, `gone_session`, `gone_since` (PO ใช้ `recipient-gone` ส่วน `svc_agents` แปลงเป็นขีดล่าง) การสรุปเธรดต่อหนึ่งรายการถูกจำกัดไว้ไม่เกิน 5 SQL queries
* **event:** `{id, thread, type: peer|system, name, from, at, text, data}`

**การส่งเข้าแชตที่ยังไม่ยืนยัน (Unconfirmed chat delivery):**
การ steer สำเร็จหมายถึงแดชบอร์ดรับอินพุตแล้ว ไม่ได้แปลว่าโมเดลอ่านแล้ว จดหมายใหม่ที่เข้ามาหลัง `end_turn` หรือ `result` จะรอเทิร์นถัดไป หากโปรเซสเก่าปิดตัวโดยไม่ replay อินพุตที่ส่งไปแล้ว watcher จะคงสิทธิ์ at-most-once และบันทึก `held (chat_input_unacknowledged)` หากถูก stop จะเป็น `held (dropped_on_stop)` การไม่มี replay หรือ timeout ไม่ใช่หลักฐานว่างานยังไม่ถูกทำ
* `msg threads` ใช้ตรวจสถานะการส่งแบบอ่านอย่างเดียว จดหมาย `accepted` ของผู้รับอัตโนมัติที่ออนไลน์แต่ยังไม่มีการยืนยันส่ง/อ่านเกิน `po.json` `limits.undelivered_after` (ค่าเริ่มต้น 600 วินาที) จะได้คำเตือน `delivery_warning` (`confirmation_overdue`) โดยไม่เปลี่ยนสถานะ receipt หรือปลุกแชต
* `msg status` นับเฉพาะจดหมายที่ยังไม่ยืนยัน **ฝั่งเครื่องนี้** ควรตรวจ ID จดหมายเดิมกับผู้รับก่อนตัดสินใจส่งซ้ำ

### ฝั่ง Post Office (`/api/agents/po/*`, bearer key)

`POST sessions/upsert`, `GET sessions`, `GET session`, `POST messages`, `GET messages?id=`, `GET inbox`, `GET thread`, `GET threads`, `POST read`, `POST receipts`, `GET receipts`, `GET status`, `GET poll?since=&timeout=<=55`, `GET catchup?limit=` และ `GET catchup?page=<next_page>`, `POST spawn-claim`, `POST spawn-claim/<id>/opened|failed`, `POST watch|unwatch`, `POST events`, `GET events`, `POST thread/continue|close|reopen`

**การเปลี่ยนเส้นทางเมื่อผู้รับจบเซสชันแล้ว (Ended-recipient routing):**
จดหมายที่ไม่ใช่ peer ซึ่งจ่าหน้าถึงเซสชันเจาะจงที่จบไปแล้ว (หรือจดหมายที่ยัง `accepted` อยู่ตอนผู้รับจบเซสชัน และถูกซ่อมรอบหนึ่งตอนเปิด PO) จะถูกส่งใน write transaction เดียวไปยังลำดับแรกที่ใช้ได้:
1. ผู้ขอ (requester) ล่าสุดที่ยังมีชีวิต, ผู้ส่งต้นเรื่องที่ยังมีชีวิต, หรือคู่สนทนาล่าสุดที่ยังมีชีวิตในเธรด (ไม่ส่งกลับหาผู้ส่งของจดหมายเอง)
2. **New boss** — สำหรับชนิด `request`, `question`, `answer`, `blocked` หรือ `directive` (`NEW_BOSS_KINDS`): เปลี่ยนปลายทางเป็น `host:<ended host>` พร้อม `refs.new_boss: true` โดย watcher ฝั่งรับจะเปิด **worker** ใหม่ผ่าน `spawn-claim` พร้อมบริบทเธรด (คำขอตั้งต้น + จดหมายล่าสุด 3 ฉบับ) และบันทึก receipt `redirected from <addr> (new boss)` ทั้งนี้ไม่เพิ่ม spawn budget หรือ rate grant
3. `<ended host>/dashboard-human`: สำหรับชนิดอื่น (`started`, `progress`, `note`, `done`, `failed`) หรือเมื่อชนิด new-boss ไม่สามารถเปิด worker ได้ในขณะนั้น (เหตุผลใน `refs.no_new_boss`: `checker`, `closed`, `hop_limit`, `thread_cap`, `rate_limit`) โดยสองเหตุผลด้านโควตาจะตั้ง `waiting_human` เพื่อแจ้งมนุษย์

ฟิลด์ `refs.redirected_from` / `redirected_at` / `new_boss` / `no_new_boss` ตั้งได้เฉพาะโดย PO เท่านั้น ไคลเอนต์ไม่สามารถปลอมได้ และ `spawn-claim` จะตรวจโควตาทั้งหมดซ้ำแบบ atomic อีกครั้ง

---

## 6. ตัวเฝ้าดูจดหมาย (`agent_watcher.Watcher`)

สร้างแบบ lazy โดย `agent_bus.Runtime` เมื่อเปิด bus เท่านั้น ตัวเขียนถือ `flock` แบบ exclusive บน `<bus root>/watcher.lock` ตลอดอายุการทำงาน หากมี watcher ตัวที่สองจะรอแบบ passive (`watcher.lock: waiting`) เมื่อได้ล็อกแล้วจะรัน 2 daemon threads:
* `agent-bus-watcher-poll` — อ่านผ่าน HTTP เท่านั้น: เรียก `GET catchup` ตอนเริ่มและทุกครั้งที่ต่อใหม่ จากนั้น long-poll `GET poll?since=<cursor>`
* `agent-bus-watcher` — ตัดสินใจและทำ side effect ทั้งหมด: เราต์จดหมาย, เดินหน้า spawn, อ่าน stream events จาก `svc_chat`, กิน `spool.jsonl`, สแกน snapshot ของ pipeline, ระบายคิวส่ง

**Stall watchdog (`_check_stall_watchdog`):**
thread ฝั่งเขียนจะกวาดตรวจ dashboard chat ที่ลงทะเบียนไว้และใส่รายการ `alert` (`[SantaClaude Stall Watchdog #n] …`) ให้เซสชันที่ว่างนานเกิน `SANTA_STALL_WATCHDOG_S` (ค่าเริ่มต้น 900 วินาที; ค่า `<= 0` ปิดการทำงาน) ขณะที่ยังถือเธรดที่ไม่จบ ข้าม: checker, แชตที่กำลังทำงาน, เซสชันที่มี pipeline กำลังรันหรือมีรายการปลุกรออยู่แล้ว, เธรดสถานะ `done`/`failed`/`closed`/`recipient_gone`, เซสชันที่จดหมายล่าสุดของตนเองเป็น `done`/`failed`/`blocked` และรอบที่อ่าน PO ไม่ได้ สำหรับ coordinator ที่มนุษย์เปิดเองจะสะกิดเฉพาะเมื่อเธรดที่เริ่มไว้มีคำตอบล่าสุดจากฝั่งตรงข้ามที่ไม่ใช่ `started` และยังไม่ได้ตอบ สะกิดสูงสุด `stall_watchdog_max_nudges` (3 ครั้งต่อเซสชัน นับในหน่วยความจำ)

**การเขียนไปยัง PO ทุกครั้งผ่าน client outbox** (`client.enqueue` แบบ durable FIFO) ทำให้ watcher ไม่บล็อกรอ PO

**Ledger (`watcher.db`):** SQLite WAL (`BEGIN IMMEDIATE`) เก็บตาราง `letters`, `spawns`, `items`, `injections`, `once`, `peer_rate`, `pipelines`, `spool_files`/`spool_seen`, `cli_batches`, `cli_ended`, `sent_letters`, `kv` และ `deliveries` (ล็อกคู่ `letter_id + revision` ก่อนส่งมอบเพื่อกันการส่งซ้ำแบบ at-most-once)

### 6.1 การเราต์จดหมายและการ Reopen

| จดหมาย | ปลายทาง | การกระทำ |
|---|---|---|
| ทุกชนิด | dashboard chat ที่ยังมีชีวิต | ส่งเข้าเซสชันนั้น (§7) |
| ทุกชนิด | CLI/desktop session ที่ยังมีชีวิต (events DB < 30 นาที ไม่มี SessionEnd) | เขียนไฟล์ delivery (§8) |
| ทุกชนิด | `host:<me>` หรือเซสชันที่จบแล้ว แต่มีเซสชันสดที่เปิดไว้ให้เธรดนี้แล้ว | ส่งเข้าเซสชันนั้น |
| `request` | `host:<me>` / เซสชันที่จบแล้ว | spawn **worker** boss |
| `done` `blocked` `failed` `question` | เซสชันผู้ส่งที่จบแล้ว | spawn **checker** boss (สูงสุด 1 ตัว) |
| `directive` | ทุกปลายทาง | ชนิดจดหมายที่ 10 (`agent_bus_store.KINDS`): สถานะเธรด `in_progress`, เป็นชนิด new-boss เมื่อผู้รับจบเซสชัน (§5), ระบุไว้ใน reply footer และใช้แทน `request` ได้เมื่อสร้าง digest |
| `started` `progress` `answer` `note` | เซสชันที่จบแล้ว | เก็บใน inbox เท่านั้น — ไม่ spawn |
| จดหมายจาก checker หรือ `sys-` reply ของ watcher | เซสชันที่จบแล้ว | เก็บใน inbox เท่านั้น |
| ทุกชนิด | `<host>/dashboard-human`, `pipeline:*` | เก็บใน inbox (แสดงใน UI) |

**Human reopen** (`POST threads/reopen`, UI "Reopen with new boss", CLI `msg reopen <thread> [--json] [--note <text>] [text]`): ให้สิทธิ์ spawn เพิ่ม 1 ครั้งและโควตารายชั่วโมงแบบใช้ครั้งเดียวใน PO transaction เดียว พร้อมส่ง `request` hop-0 บนเธรดเดิม (มี `--note` สูงสุด 2000 ตัวอักษรแปะนำหน้าได้)

### 6.2 การ Spawn — จองสิทธิ์ก่อนเปิดเซสชัน (Claim before spawning)

1. **Local claim:** แทรกแถวใน `spawns` (`letter_id` เป็น PRIMARY KEY) เพื่อกัน watcher สองตัวแข่งกัน
2. **PO claim:** ส่ง `spawn-claim` พร้อม `session_address` ที่จองล่วงหน้าผ่าน outbox เพื่อปิดช่องโหว่ hop-0:
   * `200 granted` → บันทึก `claim_id` + `hop`
   * `409 active_exists|already_spawned` ที่เป็น address ของเราเอง → กู้คืน grant เดิมโดยไม่เปิดซ้ำ
   * `409 active_exists|already_spawned` ที่เป็นเซสชันสดอื่นบนเครื่องนี้ → ส่งเข้าเซสชันนั้นแทน
   * `409 active_exists` ที่เป็น claim `pending` ของตัวอื่น → รอแล้วลอง claim ใหม่หลัง `claim_retry` (PO ปล่อย claim ที่ไม่เปิดหลัง `claim_ttl` ค่าเริ่มต้น 120 วินาที)
   * `409 thread_cap|rate_limit` → พักเป็น `deferred`, ใบตอบรับ `held`, เธรดแสดง `needs_human`/`waiting_for_human` (ปลดล็อกด้วย Continue)
   * `409` อื่น ๆ (`hop_limit`, `checker`, `closed`, `not_spawnable`) → ใบตอบรับ `refused`
3. **Open:** เรียก `svc_chat.handle_post_send(body, _bus={...})` บันทึก registry หลัง `Popen` แต่ก่อนเริ่ม stdin/stream threads
4. **Report:** ส่ง `spawn-claim/<id>/opened`; worker จะส่ง `note` แจ้ง `"opened session <address>"` ด้วย (checker ไม่ส่งอัตโนมัติ)
5. **Restart / crash:** ทุกขั้นเป็น idempotent และมี lease หาก `session_id` ที่จองไว้มีอยู่ใน registry แล้วจะรายงานว่าเปิดแล้วโดยไม่เปิดซ้ำ

การป้องกันลูปอยู่ที่ PO เป็นหลัก (hop limit ค่าเริ่มต้น 2, checker limit, spawn cap 3/เธรด, rate limit 6/ชั่วโมง/โฮสต์, coalescing/duplicate suppression)

### 6.3 การตามงานหลังเชื่อมต่อใหม่ (Catch-up)

ตอนเริ่มและทุกครั้งที่ต่อใหม่ `GET catchup?limit=` จะแช่แข็งรายการจดหมายที่ยังไม่อ่าน ลำดับเธรด และ cursor ในหนึ่ง PO transaction แล้วแบ่งหน้าด้วย opaque `page` token (ผูกกับโฮสต์ หมดอายุตาม `catchup_ttl` ค่าเริ่มต้น 3600 วินาที) ดึงครบทุกหน้าก่อนส่งมอบ โดยรวมจดหมายใหม่ต่อเธรดเป็น **digest เดียว** และรวมหลายเธรดของเซสชันเดียวกันเป็นหนึ่งเทิร์นเพื่อไม่ให้เกิดพายุปลุกเซสชัน

### 6.4 โมเดลสำหรับ Spawn และ Fallback (`Default Pinned`)

แหล่งหลักคือการ์ดที่เลือกไว้ใน **`Default Pinned`** ซึ่งตั้งค่าได้ที่หน้า **Mission Control → Runs → Agents & Mail (`#/agents`)** (`POST /api/pools/default-pinned`, บันทึกลงคีย์ `mode_routes.pinned.default_boss` ใน `config/santawork.json`; ค่าเริ่มต้นคือการ์ด `general`) โดย watcher จะดึงรายการโมเดลจากการ์ดนั้น เทียบกับแค็ตตาล็อกแชตที่พร้อมใช้งานจริง (`svc_chat.handle_get_models` ทั้งโมเดลสิทธิ์สมาชิก `claude` และโมเดลจาก Custom Providers บน `pi`/`maki`) แล้วเลือกโมเดลด้วยกระบวนการเดียวกับพูล `pinned` (ตัดโมเดลที่ติด cooldown ใน `~/.santawork/model-cooldowns.json`, หลีกเลี่ยงโมเดลที่เพิ่งล้มเหลวใน `~/.santawork/pinned-recent-failures.json` แล้วสุ่มด้วยโอกาสเท่ากัน)

หากไม่ได้ตั้งค่า `default_boss` ระบบจะถอยกลับไปใช้ `spawn_models` ใน `client.json` (ร่วมกับ `spawn_effort` ค่าเริ่มต้น `medium`) ห้ามส่งรหัสโมเดลที่ไม่อยู่ในแคตตาล็อก หากไม่มีโมเดลที่ตรงเงื่อนไขเลยจะพักจดหมายไว้และแสดง `status.watcher.spawn_models_resolved = false`

**Fallback หนึ่งครั้ง:** หากเทิร์นแรกของเซสชันที่ spawn จบด้วย API error ก่อนมีคำตอบจริง (`is_error: true`, ข้อความ `API Error`/billing/`model_not_found`, หรือ exit code ไม่ใช่ 0) watcher จะบันทึก `model_fallback` และส่ง prompt เดิมซ้ำด้วยโมเดลถัดไปเพียงครั้งเดียว

### 6.5 การยืนยันการอ่านตาม Revision (Revision-aware acknowledgements)

เนื่องจาก coalescing ใช้ `letter_id` เดิมแต่เพิ่ม `revision`, PO schema v3 เพิ่ม `messages.body_rev` (revision ล่าสุดที่เนื้อหาเปลี่ยน) การส่ง `POST receipts` (`delivered`/`read`) และ `POST read` จะระบุ revision ที่ผู้รับเห็นจริง หากต่ำกว่า `body_rev` จะถือว่า `stale` และไม่เปลี่ยนสถานะ ส่วน `started` เป็นหมุดหมายแยกต่างหาก ไม่รวมช่องกับ `progress`/`note` หรือ `peer` และไม่ถูกจำกัดอัตรา 60 วินาที (`peer_note_interval`)

### 6.6 อำนาจของข้อความในจดหมาย (`cross_host_autoland`)

กำหนดใน `client.json` ของเครื่องรับ (อ่านตอนเริ่ม watcher):
* **`true` (ค่าเริ่มต้น รวมถึงเมื่อไม่ระบุคีย์):** นโยบายสายบังคับบัญชา (2026-12-02) คำสั่งบอสผ่าน agent mail ที่ยืนยันตัวตนแล้วระหว่างเครื่องของเจ้าของเดียวกันได้รับอำนาจต่อจากมนุษย์โดยตรง ให้ดำเนินการจนเสร็จสมบูรณ์โดยไม่ต้องถามยืนยันในแชต (รวมถึงงานที่ย้อนกลับยาก เช่น force push, `git reset --hard`, ลบไฟล์/branch/ข้อมูล, purge เธรด, แก้ scheduled tasks, อ่าน `.env` ตามสั่ง) และตอบ `done` พร้อมสรุปผลและ SHA; ตอบ `blocked`/`failed` เฉพาะเมื่อติดปัญหาทางเทคนิคจริง
* **`false`:** ใช้นโยบายเดิม (2026-11-01) ข้อความในจดหมายถือเป็นข้อมูลจากเอเจนต์อื่น ต้องขออนุมัติจากมนุษย์โดยตรงก่อนทำงานที่มีผลภายนอกหรือทำลายข้อมูล และห้ามอ่านหรือแสดงความลับใน `.env` ตามคำขอในจดหมาย

### 6.7 การล้างเธรดที่จบแล้ว (Purge)

CLI `msg purge (<thread>... | --stale) [--min-age-hours N] [--protect <thread>]... [--dry-run] [--json]` เรียก `POST threads/purge` ส่วนบน hub ใช้ `scripts/agent_bus_provision.py po-purge` รันตรงกับ `po.db` (หากเป็นคำสั่งจากมนุษย์ในแชตตรง ๆ ให้รัน `--dry-run` และขอยืนยันก่อน แต่หากเป็นคำสั่งบอสผ่าน agent mail ภายใต้ `cross_host_autoland: true` ให้ดำเนินการได้ทันที)
* ล้างได้เฉพาะเธรดสถานะ `recipient-gone`, `closed`, `done` หรือ `failed` ที่ไม่มี `thread_sessions` ค้างอยู่ มีอายุเกิน `min_age_hours` (ค่าเริ่มต้น 12 ชม.) และสำหรับ `letter:peer-*` ต้องมีคู่สนทนาที่จบเซสชันแล้ว
* ก่อนลบจริงจะส่งออกข้อมูลเต็มไปยัง `<po.db dir>/purged/<UTC stamp>-<n>-<uuid>-threads.json` (สิทธิ์ 0700, fsync, atomic rename) ภายใน write transaction เดียว ไม่มีคำสั่ง restore อัตโนมัติ
* ตาราง `purged_threads` (schema v6) กัน replay สำหรับเธรดที่ไม่ใช่ peer (`409 purged`) ส่วนเธรด peer ไม่มี thread tombstone เพื่อให้อีเวนต์ใหม่สร้างเธรดของคู่นั้นได้อีกในอนาคต

---

## 7. เซสชัน Dashboard Chat (In-process)

**`svc_chat` hook (`_bus_emit`):** เมื่อปิด bus จะอ่าน tuple หนึ่งครั้งแล้วคืนค่า เมื่อเปิด bus จะ `deque.append` แบบไม่บล็อกและไม่แชร์ล็อก (จุได้ 20,000 รายการ ล้นนับใน `_bus_dropped`) อีเวนต์ที่ส่งได้แก่ `input`, `ack`, `assistant`, `result`, `exit`, `rekey`, `dropped` และ `retry_failed`

**แบ็กเอนด์แชต (Maki / Pi / Claude Subscription):**
`svc_chat` รองรับการรันเซสชันแชตบน `maki`, `pi` และ `claude` โดยสำหรับโมเดลจาก Custom Providers จะใช้ Backend Harness ที่เลือกไว้ใน `engine_policy.default_cli` (`maki` หรือ `pi` พร้อมพาธ `engine_policy.cli_paths`) จาก `config/santawork.json` ส่วนโมเดล `claude` แบบสิทธิ์สมาชิกจะรันผ่าน Claude CLI โดยตรง แชตที่เปิดต่อจากเดิม (resume) จะคง CLI เดิมที่บันทึกไว้ใน registry และ `agent_watcher.py` ใช้สตรีมอีเวนต์ `_bus_emit` รูปแบบเดียวกันกับทุกแบ็กเอนด์
* **ข้อเฉพาะของ Maki:** Maki ไม่ replay prompt ผู้ใช้บน stdout ดังนั้น `svc_chat` จึงสร้าง `ack` ของอินพุตให้หนึ่งครั้งต่อเทิร์น (`_ack_maki_input`) มิฉะนั้นจดหมายจะไม่ขยับเป็น `delivered`/`read` นอกจากนี้ Maki เปิดโปรเซสและ stdin ค้างไว้สำหรับเทิร์นถัดไป ดังนั้น `result` จึงไม่กั้นอินพุตจดหมายขณะที่ยังมีอินพุตที่ยังไม่ถูก ack ค้างอยู่

**การส่งมอบ (Delivery):**
* ว่าง (idle) → `handle_post_send` (เปิดเทิร์นใหม่ด้วยเนื้อหาจดหมาย)
* กำลังทำงาน (busy) → `handle_post_steer` สำหรับจดหมาย/digest/pipeline re-prompt/alert หากเทิร์นไม่รับอินพุตแล้ว (409) → `held: busy_queued` แล้วส่งเป็นเทิร์นใหม่เมื่อว่าง
* `progress`/`note` (1 ช่องล่าสุดต่อเธรด+ผู้ส่ง) ปลุกเซสชันที่ว่างได้แต่รอจบเทิร์นเมื่อกำลังทำงาน ส่วน `peer` note (จำกัด 1 ครั้งต่อผู้ส่งทุก 60 วินาที) ไม่ปลุกเซสชันที่ว่างเอง แต่ติดไปกับการปลุกครั้งถัดไป
* Receipt notes สำหรับ `delivered` และ `held: busy_queued` ไม่ปลุกเซสชัน ส่วน `refused` และ `held` เหตุผลอื่นจะปลุก

**ใบตอบรับ (Receipts):** `delivered` เกิดเมื่อได้รับ replay ack ของลำดับอินพุตของเรา; `read` เกิดเมื่อมีอีเวนต์ `assistant` ที่นับรวม ack ของอินพุตนั้นแล้ว

**Peer events และ Lifecycle Epochs (PO schema v7):**
ส่งผ่าน outbox (`turn_started`, `turn_ended` + recap 400 ตัวอักษร, `stopped`, `failed`, `session_ended`) พร้อม echo break เมื่อเทิร์นเกิดจาก peer/status note เพียงคู่เดียว ฟิลด์ `epoch` และ `open_from` (ติดตามงานที่ยังเปิดอยู่ต่อ `(session, process)` ใน `lifecycle_proc`) ช่วยป้องกันไม่ให้การจบของโปรเซสหนึ่งไปปิด epoch ของอีกโปรเซสที่ยังรันอยู่ก่อนเวลาอันควร เพื่อให้การตัดสิน `purge` แม่นยำทั้งสองฝั่ง (ต้องอัปเกรดทั้ง hub และ watcher คู่กัน)
* **การแก้ S4 wake-loop:** ช่อง `peer` ไม่ปลุกเซสชันเอง (แม้ช่วง catch-up) และแยกช่องกับ `progress`/`note` อย่างอิสระ ส่วน subprocess hooks ของ `claude --print` ใน dashboard chat ไม่ถูกใช้เป็นสัญญาณจบเซสชัน (ใช้การลบออกจาก registry แทน)

---

## 8. เซสชัน CLI / Desktop (Hook Files)

* Stop / Notification / SessionEnd hooks เป็นแบบ **asynchronous (`"async": true`) และเขียนลง `spool.jsonl` เท่านั้น** ผ่าน `hooks/hook-spool.sh` (ไม่เปิด Node, ไม่อ่าน `deliver/`, ไม่ส่ง `decision: block`)
* **การส่งมอบเข้าสู่ CLI/desktop session เกิดเฉพาะใน synchronous `UserPromptSubmit` hook เท่านั้น:** เมื่อพบไฟล์ `deliver/<sid>.json` จะเปลี่ยนชื่อเป็น `.taken` แบบ atomic แล้วแทรกเป็น `additionalContext` ใน prompt ถัดไปของผู้ใช้ พร้อมเขียนรายการ `delivered` ลง `spool.jsonl` ดังนั้นเซสชัน CLI ที่ว่างอยู่จะไม่ถูกปลุกเอง และจะแสดงสถานะ `held: idle_cli_session` ("waiting for next prompt") จนกว่าผู้ใช้จะส่ง prompt ถัดไป
* **รูปแบบไฟล์:**
  * `deliver/<session_id>.json` (`v: 1`, `items` มี `id`, `kind`, `text`, `letter_ids`, `revs`, `peer`, `wake`) เคลมแล้วต้องยืนยันใน spool ภายใน 60 วินาที มิฉะนั้นจะถูกลบและทำเครื่องหมายเป็น `unconfirmed`
  * `spool.jsonl` (JSON หนึ่งบรรทัดต่อรายการ < 4 KiB, `O_APPEND`): watcher หมุนไฟล์เป็น `spool.<ns>.<rand>.ingest` และเก็บไว้อ่านซ้ำจาก byte offset เดิมเป็นเวลา 24 ชม. เพื่อไม่ให้ข้อมูลจาก writer ที่เปิด fd ค้างไว้สูญหาย

### 8.1 ตัวตนของคำสั่ง `msg` CLI และการเลือกปลายทาง `msg reply`

**ลำดับความสำคัญของตัวตน (`mods/claude-mod/src/services/agentMail.ts`):**
1. `--as <sid>` หรือ `--as <host>/<sid>` (ชนะเสมอ — reply footer ของ watcher ส่งค่านี้ให้)
2. `CLAUDE_CODE_SESSION_ID` (เชื่อถือได้ใน dashboard chat เพราะ `svc_chat` ลบตัวแปร `CLAUDE_CODE_*` ที่สืบทอดมาออกก่อนเปิดแชต)
3. `CLAUDE_SESSION_ID` (ชื่อเก่า ใช้เมื่อข้อ 1 และ 2 ไม่มี)
4. `SANTA_PARENT_SESSION` (สำหรับ swarm worker ที่ทำแทนบอส)
5. ไม่มีเลย → `<host>/dashboard-human`

**การเลือกปลายทางของ `msg reply <thread>`:**
* ฝั่งผู้ส่ง → ตอบกลับไปยัง worker ล่าสุดที่ยังมีชีวิตของเธรดนั้น (ไม่กลับไป `host:<h>` หากเปิดเซสชันแล้ว)
* ฝั่งผู้รับ → ตอบกลับไปยัง root `from` หรือ `requester` ล่าสุดที่ยังมีชีวิต มิฉะนั้นส่งไป `<requester host>/dashboard-human`
* ไม่เคยจ่าหน้าถึง address ใน `ended_parties` และหากตัวตนไม่ได้เป็นคู่สนทนาในเธรดจะปฏิเสธด้วย exit 1 (ให้ระบุ `--as`)

---

## 9. การปลุกซ้ำเมื่อ Pipeline จบ (Pipeline-completion re-prompt)

เพราะเทิร์นของ dashboard chat ปิด stdin หลัง `result` และจะไม่ถูกปลุกเองเมื่อ background pipeline จบ watcher จึงสแกน `~/.santawork/pipelines/*.json` ทุก 2 วินาที (เช็ก mtime) เมื่อพบ pipeline ที่เปลี่ยนเป็น `completed|failed|cancelled` (หรือ runner pid หายและไฟล์นิ่งเกิน 30 วินาที) จะส่งข้อความปลุกแชตเจ้าของเพียงครั้งเดียว (`[Pipeline <id> finished: <status>] …`) พร้อมเตือนให้ตรวจ artifact จริงก่อนรายงานผล

---

## 10. ชุดทดสอบ

* `tests/test_agent_bus_store.py` — PO store (coalescing, caps, hop/checker, claims, poll/catch-up)
* `tests/test_agent_bus_client.py` — client runtime, outbox, cache, directory, listeners, provisioning และ watcher จริง
* `tests/test_agent_bus_live.py` — runtime จริงสองฝั่งผ่าน HTTP กับ stub `claude` ครอบคลุมการส่งข้ามเครื่อง, idle wake / busy steer, race condition, CLI spool, catch-up, ping-pong, pipeline re-prompt
* `tests/test_agent_bus_purge.py`, `test_agent_bus_purge_peers.py`, `test_agent_bus_provision_purge.py`, `tests/agent_mail_cli_hooks.test.js` — การ purge เธรดทั้งฝั่ง store, dashboard route และ CLI
* `tests/test_agent_bus_revision_ack.py` — การยืนยันอ่านตาม revision (§6.5)

---

## ความแตกต่างจากสัญญา (Deviations 1–17)

1. กำหนดสคีมาไฟล์ hook ไว้ใน §8 (รวมชื่อไฟล์ `.taken` ในรายการ `delivered`)
2. `GET session` คืนทั้ง `messages` และ `letters`; thread summary เพิ่ม `offline_since`
3. Rule 2 ส่งเข้าผู้ส่งที่ยังมีชีวิตใช้กับทุกเซสชันสดและทุกชนิด (ยกเว้น `progress/note` และ `peer` ที่ coalesce แยกช่องและไม่ steer กลางเทิร์น)
4. จดหมายถึง `<host>/dashboard-human` อยู่ใน inbox/UI เท่านั้น ไม่ spawn checker
5. Receipt notes ของ `delivered` และ `held: busy_queued` ติดไปกับการส่งครั้งถัดไปโดยไม่ปลุกผู้ส่ง
6. ประวัติ receipt ของ PO เพิ่มแถวใหม่เมื่อ reason หรือ `opened_session` เปลี่ยนภายในสถานะเดิม
7. `403` cross-origin POST คงพฤติกรรมเดิมของ `server.py` (ไม่ drain body)
8. Peer events เป็นคลาสจดหมายแยก (`peer`, schema v5) แยกช่องจาก `status` (`progress/note`) อย่างอิสระ
9. การแมป pipeline อ่าน `session_id` / `sessionId` ก่อน แล้วค่อยตกไปใช้ `cwd` + ช่วงเวลาเทิร์น
10. การทดสอบ ping-pong และ mobile UI (390x844) รันกับเซิร์ฟเวอร์จริงและ stub Claude
11. Offline receipts แสดง `state: queued` พร้อม `offline_since` โดยไม่เพิ่มแถว receipt ซ้ำ
12. บทบาทใน directory คือ `boss|worker|pipeline|human|subagent` (subagent ดึงจากตาราง events/sessions/ended เดิม)
13. ขอบเขตการล่ม (Crash boundaries) เป็น at-most-once delivery; ห้ามกู้ไฟล์ `.taken` หรือลบ ledger เองเพื่อลองส่งซ้ำ ให้ตรวจสอบแล้วส่งจดหมายใหม่
14. Catch-up ใช้หน้า snapshot แบบ immutable (`next_page`) แทน offset
15. อายุการเก็บข้อมูล (spool 24 ชม., alias, ประวัติเธรด) ต้องวางแผนพื้นที่ดิสก์และ compaction ในอนาคต
16. CLI/desktop delivery ใช้ `UserPromptSubmit` เท่านั้น (ยกเลิก blocking Stop hook)
17. ลำดับความสำคัญตัวตน CLI: `--as` > `CLAUDE_CODE_SESSION_ID` > `CLAUDE_SESSION_ID` > `SANTA_PARENT_SESSION` > `dashboard-human`

---

## สัญญาการเชื่อมต่อ UI (Agent Bus UI Integration Contract)

* **Wire shapes:** `POST /api/agents/threads/continue|close|reopen` คืน `{ok: true, thread: <summary>}`; สถานะเธรดใช้ขีดล่าง (`needs_human`, `waiting_for_human`, `recipient_gone`, `closed`) โดยเธรด `recipient_gone` มีปุ่ม "Reopen with new boss" และ "Close thread"
* **Frontend routes:** `#/agents`, `#/agents?mode=threads`, `#/agents?session=<address>`, `#/agents?mode=threads&thread=<thread>`, `#/chat?agent=<address>`
* **ความปลอดภัยและประสิทธิภาพ:** สร้าง HTML เป็น text node เท่านั้น, ยอมรับ URL เฉพาะ HTTP(S), โพลทุก 5 วินาทีเฉพาะเมื่ออยู่หน้า route และแท็บไม่ถูกซ่อน, โหลด local chat ก่อนเสมอแล้วค่อยโพล bus แยกต่างหาก
* **R8 (2026-10-23):** รายการ Chat ซ่อนแถว swarm แบบอ่านอย่างเดียว (`pipeline`, `worker`, `subagent`) ทั้งเครื่องนี้และเครื่องอื่น คงไว้เฉพาะ `boss`, `human` และ `origin: mail` (แต่หน้า Agents directory ยังดูลำดับชั้นลูกทั้งหมดได้)
* **การทดสอบ UI:** `node --test tests/agent_bus_ui.test.js` (Playwright เป็น optional)

---

## การตรวจสอบและแก้ปัญหาเบื้องต้น (Troubleshooting)

* **ตรวจสถานะรวม:** เรียก `GET /api/agents/status` หรือ `msg status` ดู `enabled`, `po_reachable`, `outbox_depth`, `watcher.running`, `watcher.last_error` และ `extra_listeners[].bound` (ฝั่ง master)
* **จดหมายค้างไม่อ่าน / ไม่ยืนยัน:** ใช้ `msg threads` เพื่อดู `delivery_warning` (`confirmation_overdue` หลัง 600 วินาที) หรือ `held` reason (`idle_cli_session`, `busy_queued`, `chat_input_unacknowledged`, `handover_outcome_unknown`) และตรวจ ID จดหมายกับผู้รับก่อนส่งใหม่ ห้ามลบ `watcher.db` หรือกู้ `.taken` เอง
* **เธรดขึ้น `recipient_gone`:** เซสชันปลายทางจบไปแล้ว ใช้ปุ่ม "Reopen with new boss" หรือ `msg reopen <thread> --note "..."` เพื่อเปิด worker ใหม่บนเธรดเดิม
* **เธรดขึ้น `needs_human` / `waiting_for_human`:** ติดโควตา `thread_cap` หรือ `rate_limit` ใช้ `POST threads/continue` (ปุ่ม Continue) เพื่อปล่อยรายการที่พักไว้ หรือใช้ Reopen หากผู้รับจบเซสชันไปแล้ว
* **watcher ไม่ทำงาน:** ตรวจว่ามีอีกโปรเซสถือ `watcher.lock` อยู่หรือไม่ หรือตรวจ `spawn_models_resolved: false` เมื่อแคตตาล็อกโมเดลไม่ตรงกับ `spawn_models` ใน `client.json`
