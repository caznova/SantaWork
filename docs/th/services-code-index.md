# บริการดัชนีโค้ดและตัวเฝ้าดูโฟลเดอร์ในตัวของ SantaWork (`#/codeindex`)

> 🌐 **ภาษา:** [English](../../services/code-index/README.md) | **ภาษาไทย**

ใน **SantaWork v2** ระบบดัชนีโค้ด (**Built-in Code Index** และ **Code-Index Watcher**) ทำงานอยู่ภายในโปรเซสเดียวกับเซิร์ฟเวอร์ SantaWork บนพอร์ต `19898` (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) ผ่านโมดูล [`dashboard/central/builtin_codeindex.py`](../../dashboard/central/builtin_codeindex.py) และ [`dashboard/central/codeindex_watcher.py`](../../dashboard/central/codeindex_watcher.py) **โดยไม่ต้องติดตั้ง Qdrant หรือ Ollama ภายนอก ไม่ต้องใช้ GPU ไม่มีไฟล์ `.plist` หรืองานตั้งเวลาผ่าน `launchd` และไม่มีระบบแจ้งเตือนผ่าน Telegram**

*(หมายเหตุ: โฟลเดอร์ `services/code-index/` เก็บโค้ดบริการแยกเดี่ยวรุ่นดั้งเดิมไว้เพื่อการอ้างอิงและความเข้ากันได้ของไลบรารีเท่านั้น ในการใช้งาน SantaWork ปัจจุบันไม่ต้องรันสคริปต์เริ่มบริการแยกจากโฟลเดอร์ดังกล่าว)*

## สถาปัตยกรรมการจัดเก็บและการสร้างเวกเตอร์บน CPU

- **ฐานข้อมูล SQLite WAL (`~/.santawork/central/code_index.db`):** จัดเก็บข้อมูลภายใต้ `SANTAWORK_HOME` (`~/.santawork/`) ประกอบด้วยตาราง `files`, `chunks`, `chunk_vectors` และ `sync_generations`
- **การสกัดโครงสร้างสัญลักษณ์ (Structural Symbol Extraction):** แยกส่วนโค้ดพร้อมบันทึกหมายเลขบรรทัดและชื่อสัญลักษณ์ (`def`, `class`, `function`, `interface`, `type`, `struct`, `enum`, `func`, `fn`, `protocol`, `trait`, `impl`, `extension`) รองรับทั้ง Python, TypeScript, JavaScript, Swift, Rust, Go และภาษาหลักอื่น ๆ (เพดานขนาดต่อบล็อก `MAX_CHUNK_LINES = 120` บรรทัด)
- **การฝังเวกเตอร์ความหมายบน CPU และแคช SHA-256:** ใช้ [`CpuEmbedder`](../../dashboard/central/cpu_embedder.py) รันโมเดล `onnx-community/embeddinggemma-300m-ONNX` (`768` มิติ) บน ONNX Runtime (`CPUExecutionProvider`) โดยคำนวณค่าแฮช SHA-256 ของแต่ละ chunk เก็บไว้ใน `chunk_vectors` ทำให้ไฟล์หรือบล็อกโค้ดที่ไม่เปลี่ยนแปลงไม่ถูกนำมาสร้างเวกเตอร์ซ้ำ (และมีระบบ Re-index อัตโนมัติเมื่อเปลี่ยนรุ่นโมเดลหรือจำนวนมิติ)
- **การกรองไฟล์อัตโนมัติ:** เคารพกฎใน `.gitignore` ของโปรเจกต์ และข้ามโฟลเดอร์ build/cache โดยอัตโนมัติ (ได้แก่ `.git`, `node_modules`, `.venv`, `venv`, `.worktrees`, `dist`, `build`, `__pycache__`, `target`, `.gradle`, `Pods` ฯลฯ) รวมถึงข้ามไฟล์ไบนารีและไฟล์ที่มีขนาดเกิน `256 KB`

## การเฝ้าดูโฟลเดอร์และการจัดการใน Mission Control

ตัวเฝ้าดูโฟลเดอร์ (`CodeIndexWatcher`) เริ่มทำงานเป็นเธรดเบื้องหลังอัตโนมัติพร้อมกับเซิร์ฟเวอร์ SantaWork (`CentralServicesManager.start_background_daemons`) คุณสามารถจัดการโฟลเดอร์ที่ทำดัชนีได้จาก 2 หน้าจอใน Mission Control:

1. **Brain → Index (`#/codeindex`):**
   - กดปุ่ม **+ Add Watched Folder** แล้วระบุพาธโฟลเดอร์โปรเจกต์บนเครื่องที่รันเซิร์ฟเวอร์ SantaWork
   - ตรวจสอบสถานะการซิงก์ จำนวนไฟล์ที่ทำดัชนีแล้ว (`files_indexed`) และข้อผิดพลาดล่าสุด (ถ้ามี)
   - กด **Sync Now** เพื่อสั่งสแกนและอัปเดตดัชนีทันที หรือกด **Remove** เพื่อหยุดเฝ้าดูโฟลเดอร์นั้น
2. **Settings → General & Services (`#/settings`):**
   - จัดการรายการโฟลเดอร์เฝ้าดูได้จากหน้าตั้งค่ารวมศูนย์ พร้อมระบุรหัสโปรเจกต์ (`project_id`) ตามต้องการ
   - เปิด **Auto-Add** เพื่อให้ระบบเพิ่มโฟลเดอร์โปรเจกต์ที่เซสชันกำลังเข้าทำงาน (`notify_active_cwd`) เข้าสู่รายการเฝ้าดูโดยอัตโนมัติ หรือกำหนดโฟลเดอร์รากสำหรับสแกนค้นหาโปรเจกต์ (scan roots)

## เส้นทาง API และการใช้งานผ่าน MCP / Worker CLI

บริการดัชนีโค้ดเปิดรับคำขอภายใต้ `/api/central/code-index/` บนเซิร์ฟเวอร์พอร์ต `19898` โดยเข้ากันได้กับ `mods/claude-mod/src/services/codeIndex.ts` และเครื่องมือค้นหาโค้ดของ worker ทุกตัว:

| เส้นทาง (ต่อจาก `/api/central/code-index`) | หน้าที่ |
|---|---|
| `GET /health` | ตรวจสถานะความพร้อมของบริการดัชนีโค้ดในตัว |
| `POST /api/v1/search` | ค้นหาโค้ดและสัญลักษณ์ รองรับทั้งการค้นหาเชิงโครงสร้าง ความหมายด้วยเวกเตอร์ และโหมดผสมอัตโนมัติ (`auto`) |
| `GET /api/v1/projects` | แสดงรายการโปรเจกต์และสถิติดัชนีทั้งหมดในคลัง |
| `POST /api/v1/index_local` | สั่งทำดัชนีโฟลเดอร์ในเครื่องโดยตรง |
| `POST /api/v1/admin/delete_project` | ลบข้อมูลดัชนีของโปรเจกต์ที่ระบุออกจากฐานข้อมูล |
| `POST /sync/begin`, `/sync/files`, `/sync/commit`, `/sync/inventory` | โปรโตคอลซิงก์ไฟล์แบบส่วนต่าง (delta sync) แยกตามรุ่น (`sync_generations`) |
| `POST /mcp` | อินเทอร์เฟซ JSON-RPC (`tools/list`, `tools/call`) สำหรับให้เอเจนต์และ CLI เรียกค้นหาโค้ดมาตรฐานเดียวกับ MCP |

## การทำงานร่วมกับ SantaWork Network (`#/network`)

เมื่อเชื่อมต่อหลายเครื่องเข้าด้วยกันผ่านหน้า **Network (`#/network`, `/api/network/*`)** (หรือผ่านคำสั่ง CLI `network` / alias `mesh`):

- เครื่องที่ถูกเลือกเป็น **Master** จะเป็นผู้ประมวลผล `CpuEmbedder` และให้บริการค้นหาดัชนีโค้ดส่วนกลาง
- เครื่องสมาชิก (Follower) จะปลดโมเดล embedder ออกจากหน่วยความจำทันทีเพื่อประหยัด RAM และส่งต่อคำขอค้นหา/ซิงก์ดัชนีโค้ดไปยัง Master โดยอัตโนมัติ
- คำขอจัดการตัวเฝ้าดูโฟลเดอร์ในเครื่อง (`api/v1/watchers*`) จะยังคงประมวลผลบนเครื่องเจ้าของไฟล์แต่ละเครื่องโดยไม่ถูกส่งต่อไปยัง Master เพื่อให้พาธของโฟลเดอร์บนดิสก์ถูกต้องตรงตามเครื่องที่เก็บซอร์สโค้ดจริงเสมอ
