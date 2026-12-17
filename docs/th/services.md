# บริการส่วนกลางของ SantaWork (Built-in CPU 100%)

> 🌐 **Language:** [English](../../services/README.md) | **ภาษาไทย**

เมื่อเริ่มต้น[เซิร์ฟเวอร์ SantaWork](../../README.th.md) บนพอร์ต `19898` (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) หรือเปิดแอปเดสก์ท็อป `SantaWork.app` [ตัวจัดเส้นทางส่วนกลาง](../../dashboard/central/router.py) (`CentralServicesManager`) จะรันบริการส่วนกลางและงานดูแลเบื้องหลังทั้งหมด **ภายในโปรเซสเดียวกันบน CPU 100%** โดยจัดเก็บฐานข้อมูล SQLite WAL ไว้ที่ `~/.santawork/central/*.db` (`SANTAWORK_HOME`)

- **ไม่ต้องติดตั้งแยก:** ไม่ต้องรันแต่ละโฟลเดอร์ใน `services/` เป็นโปรเซสแยก ไม่ต้องใช้ GPU ไม่ต้องติดตั้งฐานข้อมูลเวกเตอร์ภายนอก (เช่น Qdrant หรือ Ollama) **ไม่มีไฟล์ `.plist` หรือบริการ `launchd`** และ **ไม่มีระบบแจ้งเตือนผ่าน Telegram**
- **การฝังเวกเตอร์บน CPU:** ติดตั้งแพ็กเกจจาก `requirements.txt` ที่รากของโปรเจกต์เพียงครั้งเดียว [ตัวสร้างเวกเตอร์บน CPU](../../dashboard/central/cpu_embedder.py) จะดาวน์โหลดโมเดล `onnx-community/embeddinggemma-300m-ONNX` (`768` มิติ รุ่น INT8 Quantized) อัตโนมัติเมื่อใช้งานครั้งแรก เก็บแคชไว้ในเครื่อง และประมวลผลผ่าน ONNX Runtime ด้วย `CPUExecutionProvider` (ดูตารางผลทดสอบภาษาไทยและข้ามภาษาได้ที่ [README.th.md](../../README.th.md#ผลทดสอบ-benchmark-ภาษาไทยและข้ามภาษา-cpu-onnx-int8-บนคลังข้อมูลจริง))

## เส้นทางบริการและฐานข้อมูลในตัว

ทุกบริการเรียกใช้งานผ่านเส้นทาง `/api/central/<service>/<subpath>` บนเซิร์ฟเวอร์ SantaWork เดียวกัน:

| บริการ | ฐานข้อมูลใน `~/.santawork/central/` | หน้าที่หลัก | ตัวอย่างเส้นทางใต้ `/api/central/` |
|---|---|---|---|
| **Worker-Memory + Knowledge Gate** | `worker_memory.db` | จัดเก็บและค้นคืนความจำของโปรเจกต์ คัดกรองความลับ/ขยะ และพักข้อเสนอจาก swarm ไว้รอตรวจใน **Brain → Gate (`#/knowledge`)** | `worker-memory/v1/santa/recall`, `worker-memory/v1/knowledge/proposals` |
| **Skill-Resolver (Opt-in)** | `skills_store.db` | เลือกสกิลให้ตรงกับงานแบบ Just-in-Time (JIT) โดยคลังเริ่มต้นว่างเปล่า (`0` skills, `0` injected stats) ซิงก์เฉพาะเมื่อสั่งแบบ opt-in | `skill-resolver/rpc` |
| **Code-Index & Watcher** | `code_index.db` | สกัดโครงสร้างสัญลักษณ์ ฝังเวกเตอร์ความหมาย และเฝ้าดูการเปลี่ยนแปลงของโฟลเดอร์โปรเจกต์อัตโนมัติในโปรเซส | `code-index/api/v1/search`, `code-index/mcp` |

## การดูแลความจำ คลังสกิล และดัชนีโค้ดใน Mission Control

- **Worker-Memory & Memory Reorganizer (`#/memory` และ `#/settings`):**
  - ในหน้า **Brain → Memory (`#/memory`)** กด **Reorganize Memory** เพื่อจำลองการจัดระเบียบทุกขอบเขตแบบไม่แก้ข้อมูลจริง (`POST /api/svc/memory/reorganize` ด้วย `{"apply": false}`) และกด **Apply Reorganize** (`{"apply": true}`) เพื่อจัดระเบียบจริงพร้อมบันทึกสแนปช็อตสำรองอัตโนมัติ
  - ในหน้า **Settings (`#/settings`)** สามารถปรับเกณฑ์ความคล้าย เปิดตารางเวลาจัดระเบียบอัตโนมัติภายในโปรเซส หรือกด **Restore Snapshot** เพื่อกู้คืนข้อมูลย้อนหลังได้ทันที
- **Central Skills แบบ Opt-in (`#/skills`):**
  - คลังสกิลส่วนกลางเริ่มต้นที่ **`0` skills และ `0` injected stats** เพื่อป้องกันสกิลขยะสะสมโดยไม่ตั้งใจ การนำสกิลเข้าคลังทำแบบ opt-in เท่านั้น
  - ในหน้า **Brain → Skills (`#/skills`)** มีปุ่ม **Clear Inject Stats** สำหรับรีเซ็ตสถิติการฉีดสกิล และปุ่ม **Clear Central Skills** สำหรับล้างสกิลทั้งหมดในคลังส่วนกลาง
- **Code-Index Watcher (`#/codeindex` และ `#/settings`):**
  - ในหน้า **Brain → Index (`#/codeindex`)** กด **+ Add Watched Folder** เพื่อเพิ่มพาธโฟลเดอร์บนเครื่องที่รันเซิร์ฟเวอร์ SantaWork ตรวจจำนวนไฟล์และสถานะล่าสุด กด **Sync Now** เพื่อสแกนทันที หรือกด **Remove** เพื่อหยุดเฝ้าดู
  - ในหน้า **Settings (`#/settings`)** สามารถเปิด **Auto-Add** เพื่อเพิ่มโปรเจกต์ที่กำลังใช้งานให้อัตโนมัติ หรือกำหนดโฟลเดอร์รากสำหรับค้นหาโปรเจกต์ (scan roots) ดูรายละเอียดเพิ่มเติมใน [คู่มือดัชนีโค้ด](services-code-index.md)

## URL เชื่อมต่อม็อดและเครือข่าย SantaWork Network

- **Mod Connection URLs:** ม็อด Boss ทั้ง 5 แบบอ่านค่าการเชื่อมต่อจาก `<mod>/config/mod-connection.json`, `~/.santawork/mod-connection.json` (หรือ `~/.santawork/mods/<mod>.json` และ `mods/<mod>/santawork.config.json`) และ `SANTAWORK_DASHBOARD_URL` โดยสามารถคัดลอก URL ทั้งแบบในเครื่อง เครือข่าย LAN และอุโมงค์ระยะไกลได้ในคลิกเดียวจากหน้า **Settings (`#/settings`)** หรือปุ่มบนแถบเครื่องมือของแอป macOS
- **SantaWork Network และการเลือกเครื่อง Master (`#/network`):**
  - เปิดหน้า **Network (`#/network`, `/api/network/*`)** (เปลี่ยนชื่อจาก `Mesh`) เพื่อสร้าง **Invite Token** และจับคู่เครื่องเข้าด้วยกัน ระบบจะตั้งค่าทั้ง Agent Mail และบริการส่วนกลางให้อัตโนมัติ
  - เมื่อเลือกเครื่องใดเป็น **Master** เครื่องสมาชิก (Follower) จะปลดโมเดล CPU embedder ออกจากหน่วยความจำ (RAM) ทันที แล้วส่งต่อคำขอบริการส่วนกลางไปยัง `{master_url}/api/central/<service>/<subpath>` พร้อมหัวป้องกันลูป `X-SantaWork-Mesh-Forward: 1` ในขณะที่ตัวเฝ้าดูโฟลเดอร์ดัชนีโค้ดยังคงอ่านไฟล์จากพาธในเครื่องเจ้าของไฟล์ตามปกติ
  - สามารถสลับเครื่อง Master ได้ตลอดเวลาในหน้า `#/network` หรือผ่าน CLI ด้วย `node mods/claude-mod/dist/index.js network set-master <node_id>` (รองรับทั้งคำสั่ง `network` และ alias `mesh`)
