# SantaWork

> 🌐 **Language:** [English](README.md) | **ภาษาไทย**

[![License: MIT](https://img.shields.io/badge/License-MIT-2563eb.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg?logo=python&logoColor=white)](dashboard/)
[![TypeScript & JavaScript](https://img.shields.io/badge/TypeScript%20%7C%20JavaScript-Node.js%2020%2B-3178c6.svg?logo=typescript&logoColor=white)](mods/)
[![Swift](https://img.shields.io/badge/Swift-macOS%20AppKit-f05138.svg?logo=swift&logoColor=white)](apps/macos/)
[![Rust](https://img.shields.io/badge/Rust-Tauri%20v2-f97316.svg?logo=rust&logoColor=white)](apps/tauri/Cargo.toml)
[![Platforms](https://img.shields.io/badge/Platforms-macOS%20%7C%20Windows%20%7C%20Linux-10b981.svg)](apps/desktop/README.md)

**SantaWork** คือแอปที่ออกแบบมาสำหรับผู้ที่มีผู้ให้บริการโมเดล (Model Providers) หรือเครื่องมือ CLI หลายค่าย เช่น **Claude**, **Codex**, **Antigravity (`agy`)**, **Muse** รวมถึง Custom API Providers ต่าง ๆ แล้วต้องการแบ่งและจับคู่งานที่สั่งไปยังโมเดลให้เหมาะสมกับลักษณะงาน รวมถึงสุ่มหรือกระจายงานลงแต่ละโมเดลในพูลที่กำหนดเองได้ (`fast` และ `pinned`)

- **สลับไปใช้โมเดลเจ้าอื่นอัตโนมัติ & คัดกรองงานด้วย Jev:** เมื่อโมเดลตัวใดติดโควตาเต็มหรือเกิดข้อผิดพลาดระหว่างทำงาน ระบบจะสลับไปใช้โมเดลเจ้าอื่นในพูลรับช่วงงานต่อให้อัตโนมัติ พร้อมตัวช่วย **Jev Auto-Picker** (`jev-1.13-free` ค่าเริ่มต้นใช้ฟรี) ที่วิเคราะห์เนื้อหางานแล้วจับคู่เข้าการ์ดโมเดลที่ถนัดงานนั้นโดยอัตโนมัติ
- **รันขนานใน Git Worktree แยกอิสระ & เฝ้างานยาวจนจบ 100%:** แตกงานย่อยไปรันหลายโมเดลพร้อมกันใน Git Worktree แยกส่วนโดยไม่กวนไฟล์ที่กำลังแก้ไขอยู่ และมีระบบ **Project Goal** คอยดัน Milestone ถัดไปต่ออัตโนมัติ (เช่น สั่งงานทิ้งไว้ข้ามคืนบนเครื่องที่บ้านจนครบ 100%)
- **เชื่อม Computer Lab ที่บ้านคู่กับโน้ตบุ๊กทำงาน:** เหมาะอย่างยิ่งสำหรับผู้ที่มีเครื่องที่เปิดรันตลอดเวลาที่บ้านควบคู่กับโน้ตบุ๊กพกพา สามารถโยนงานสลับไปมาระหว่างสองเครื่องขึ้นไปได้อย่างต่อเนื่อง:
  - **คลังความรู้ส่วนกลางชุดเดียวกันทุกเครื่อง:** มีระบบ **Skill-Resolver**, **Memory** (พร้อม Knowledge Gate) และ **Code-Index แบบ Hybrid** (ค้นหาทั้งโครงสร้างโค้ดและความหมาย) รันอยู่บนเครื่องที่ตั้งเป็น **Master** ทำให้ทุกเครื่องในเครือข่ายมีคลังความรู้เหมือนกันทั้งหมด
  - **สื่อสารข้ามเครื่องด้วย Agent Mail แม้เครื่องดับแล้วเปิดใหม่:** การสั่งงานและส่งผลลัพธ์ระหว่างเครื่องทำงานผ่านระบบ **Agent Mail** แบบเก็บคิวถาวร (Store-and-Forward) ทำให้งานเดินหน้าต่อได้อัตโนมัติ แม้เครื่องใดเครื่องหนึ่งจะปิดพัก ออฟไลน์ หรือดับไปแล้วเปิดกลับขึ้นมาใหม่
- **All-in-One Native App บน CPU ล้วน & เข้าควบคุมจากที่ไหนก็ได้:** ทำงานครบจบในแอปเดียวบน CPU โดยพับซ่อนลงถาดเมนู (Tray) ได้ ไม่ต้องติดตั้ง Docker, Qdrant, Ollama หรือใช้การ์ดจอแยก พร้อมเปิด **Tailscale Funnel** หรือ **Cloudflare Tunnel** เพื่อเข้าดูและสั่งงานผ่านเว็บหรือมือถือจากนอกบ้านได้ทันที

ภายในระบบ เซสชัน **Boss** จะทำหน้าที่วางแผนงาน กระจายกราฟงานตามลำดับการพึ่งพา (DAG) ให้แก่ worker และติดตามผลแบบสดใน **Mission Control** (`http://127.0.0.1:19898`) โดยเลือก Boss harness แยกจากการรัน worker ได้อย่างอิสระ ซึ่ง SantaWork แบ่งวิธีสั่งรัน worker ตามประเภทของโมเดลอย่างชัดเจน:

- **กรณีเป็นโมเดลแบบ API (Custom Providers เช่น OpenRouter, DeepSeek, Together หรือ API ที่เข้ากันได้กับ OpenAI/Anthropic):** ระบบจะใช้ **`pi`** หรือ **`maki`** เป็น **worker harness** (`engine_policy.default_cli`) ในการขับเคลื่อนโมเดลและเชื่อมต่อปลายทาง API, พร็อกซีสำรอง (Proxy Pool) และเครื่องมือเฉพาะงานให้อัตโนมัติ
- **กรณีเลือกโมเดลแบบ CLI (`agy`, `muse`, `claude` แบบ Subscription):** ระบบจะ **ครอบและเรียกสั่งงานโปรแกรม CLI ตัวนั้นโดยตรง** ใน Git worktree แยกอิสระ โดยไม่ผ่าน `pi` หรือ `maki`

## ตัวอย่างหน้าจอการใช้งานสำคัญ (Screenshots)

### 1. รันฝูง Worker ขนานหลายค่ายและสลับค่ายอัตโนมัติ (`#/swarm`)
กระจายงาน DAG ขนานกันทั้งโมเดลแบบ CLI (`claude`, `agy`, `muse`) และโมเดลแบบ API (`openrouter` รันผ่าน `maki`, `deepseek` รันผ่าน `pi`) ใน Git worktree แยกส่วน:

![Live Ops Swarm — การกระจายงาน DAG ขนานหลายผู้ให้บริการ](docs/images/live-ops-swarm.png)

### 2. จัดการพูลโมเดล แถบสีแยกค่าย และตั้งค่า `Pi` / `Maki` Harness (`#/pool`)
ตั้งค่าพูลหมุนเวียน `fast` และการ์ดงาน `pinned` พร้อมแถบสีแยกผู้ให้บริการ พักโมเดลที่ติดโควตาอัตโนมัติ และกำหนดพาธ binary ของ `Pi` / `Maki` สำหรับรันโมเดลแบบ API:

![Model Pools — พูลโมเดล แถบสีแยกผู้ให้บริการ และ Pi/Maki Harness](docs/images/model-pools.png)

### 3. เชื่อมต่อ Custom API Providers ผูก Proxy Pool และกรองซ่อนโมเดล (`#/providers`)
เพิ่มผู้ให้บริการ API ภายนอก เลือกผูกลำดับพร็อกซีสำรองจาก Proxy Pool กดดึงรายชื่อโมเดลล่าสุด และกด Ignore เพื่อซ่อนโมเดลที่ไม่ต้องการออกจากหน้า Pools:

![Custom Providers — ผูกพร็อกซีสำรองและคัดกรองรายการโมเดล](docs/images/custom-providers.png)

### 4. เครือข่ายหลายเครื่องและคลังความรู้กลางบนเครื่อง Master (`#/network`)
เชื่อมเครื่อง Computer Lab ที่เปิดตลอดเวลา (**Master** รันบริการ CPU กลาง: Skill-Resolver, Memory + Knowledge Gate และ Hybrid Code-Index) เข้ากับโน้ตบุ๊กทำงานให้ใช้คลังความรู้ชุดเดียวกันทั้งหมด:

![SantaWork Network — เชื่อมเครือข่ายและตั้งเครื่อง Master](docs/images/network-master.png)

### 5. โยนงานข้ามเครื่องผ่าน Agent Mail แม้เครื่องปิดพักและเปิดใหม่ (`#/agents`)
ส่งต่องานระหว่างโน้ตบุ๊กกับเครื่องที่บ้านผ่านคิวถาวร (Store-and-Forward) พร้อมใบตอบรับสถานะข้อความ และตั้งค่าการ์ด **`Default Pinned`** สำหรับเอเจนต์ที่ถูกปลุกขึ้นมาทำงาน:

![Agents & Mail — สื่อสารและโยนงานข้ามเครื่องด้วย Agent Mail](docs/images/agents-mail.png)

### 6. คัดลอก URL เชื่อมต่อม็อด ตั้งภาษาตอบกลับ เปิด Tunnel และตั้งค่า Jev (`#/settings`)
คัดลอก Mod Connect URLs ในคลิกเดียว เลือกภาษาตอบกลับ เปิด **Tailscale Funnel / Cloudflare Tunnel** อัตโนมัติ ตั้งค่า **`jev-1.13-free`** และจัดการโฟลเดอร์เฝ้าดู Code-Index:

![Settings — ตั้งค่า Mod Connect URLs, Auto-Tunnel, Jev และ Code-Index Watcher](docs/images/settings-jev-tunnel.png)

## การติดตั้ง

รันคำสั่งจากโฟลเดอร์รากของโปรเจกต์ โดยติดตั้ง Git, Node.js พร้อม npm, Python 3 และ CLI ที่ต้องการใช้งานไว้ล่วงหน้า บน macOS ขั้นตอน build จะเรียก `/usr/bin/clang` เพื่อสร้างโปรแกรมช่วยตรวจสอบเจ้าของโปรเซสด้วย ไม่ว่าจะเลือกใช้ Boss harness แบบใด ให้ build แกนกลาง TypeScript หนึ่งครั้งดังนี้

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
(cd mods/claude-mod && npm ci && npm run build)
```

### รายละเอียดโมเดล ONNX ที่ใช้ในระบบ (ดาวน์โหลดจาก Hugging Face)

SantaWork ใช้ **โมเดล ONNX เพียงตัวเดียวร่วมกันทั้งระบบ** รันบน CPU (`dashboard/central/cpu_embedder.py`) สำหรับบริการส่วนกลางทั้ง 3 ส่วน (**Worker-Memory + Knowledge Gate**, **Skill-Resolver** และ **Hybrid Code-Index**) โดยไม่ได้ฝังไฟล์โมเดลไว้ใน Git repo เพื่อให้ตัวโปรเจกต์มีขนาดเบา แต่ตอนติดตั้งและเริ่มใช้งานครั้งแรก ตัวแอปจะ **ดาวน์โหลดโมเดลจาก Hugging Face Hub อัตโนมัติ** (`huggingface_hub` รีโปสาธารณะ ไม่ต้องล็อกอินหรือใส่ Token) เพียงครั้งเดียวแล้วเก็บแคชไว้ในเครื่องถาวร:

| รายการ | รายละเอียด |
|---|---|
| **รีโปบน Hugging Face** | [`onnx-community/embeddinggemma-300m-ONNX`](https://huggingface.co/onnx-community/embeddinggemma-300m-ONNX) (เปลี่ยนได้ผ่าน `SANTAWORK_EMBED_MODEL`) |
| **ไฟล์ที่ดาวน์โหลดและขนาด** | `onnx/model_quantized.onnx` + `onnx/model_quantized.onnx_data` (~295 MB รุ่น INT8 Quantized พร้อมไฟล์น้ำหนักคู่กัน; หากรีโปที่กำหนดเองไม่มีไฟล์นี้จะใช้ `onnx/model.onnx` แทน) + `tokenizer.json` (~19 MB) — **รวมประมาณ 315 MB** |
| **สเปกเวกเตอร์และภาษาที่รองรับ** | เวกเตอร์ EmbeddingGemma-300M ขนาด `768` มิติ (ใส่ prefix `task: search result \| query: ` / `title: none \| text: `, ใช้เอาต์พุต `sentence_embedding` + L2 normalization, รองรับสูงสุด `2,048` โทเคน, รองรับการตัดมิติแบบ Matryoshka MRL เช่น `SANTAWORK_EMBED_DIM=384` และมีระบบ Re-index เวกเตอร์ใน SQLite อัตโนมัติเมื่อเปลี่ยนโมเดลหรือจำนวนมิติ) |
| **เอนจินประมวลผล** | `onnxruntime` บังคับรันบน CPU ล้วน (`CPUExecutionProvider` ไม่ใช้ GPU/CUDA/Metal) ร่วมกับ `tokenizers` |
| **โฟลเดอร์เก็บแคชในเครื่อง** | `~/.santawork/models/embeddinggemma-300m-ONNX/` (กำหนดพาธเองสำหรับการติดตั้งแบบ Offline ได้ผ่าน `SANTAWORK_MODELS_DIR`) |
| **การทำงานบนเครื่องลูกข่าย (Follower)** | เครื่องที่ต่อเข้า **SantaWork Network (`#/network`)** ในฐานะลูกข่ายจะส่งคำขอไปประมวลผลที่เครื่อง **Master** (พร้อม `unload()` คืน RAM ในเครื่องตัวเอง) จึงไม่จำเป็นต้องโหลดหรือรันโมเดล ONNX บนเครื่องลูกข่าย |

หากต้องการสั่งดาวน์โหลดโมเดล ONNX จาก Hugging Face มาเก็บไว้ล่วงหน้าทันทีตั้งแต่ขั้นตอนติดตั้ง (เช่น ก่อนพกโน้ตบุ๊กออกไปใช้งานแบบ Offline) รันคำสั่งนี้ได้ครับ:

```sh
.venv/bin/python -c "from dashboard.central.cpu_embedder import CpuEmbedder; CpuEmbedder().ensure_loaded()"
```

#### ผลทดสอบ Benchmark ภาษาไทยและข้ามภาษา (CPU ONNX INT8 บนคลังข้อมูลจริง)

ทดสอบบน `onnxruntime` (`CPUExecutionProvider`, `intra_op_num_threads=2`, `inter_op_num_threads=1`, `max_length=512`, ไฟล์ INT8 `model_quantized.onnx`) กับคลังข้อมูลใช้งานจริง **436 รายการ** (ความจำ Worker Memory **91 รายการ**, สกิลภาษาอังกฤษ **64 สกิล** และบล็อกซอร์สโค้ด **281 บล็อก** จาก 77 ไฟล์) ด้วย **คำถามภาษาไทย 80 ข้อ** (รวมคำสั่งภาษาไทยล้วนที่ไม่มีคำศัพท์ภาษาอังกฤษซ้อนทับเลย เพื่อวัดความแม่นยำของเวกเตอร์ความหมาย 100%):

| โมเดล (ONNX INT8) | มิติ (Max Ctx) | ขนาดไฟล์ | Overall R@1 | Overall R@3 | MRR@10 | Memory R@1 (ไทย→อังกฤษ) | Skill R@1 (ไทยล้วน) | Code R@1 (ไทย→โค้ด) | Cosine Margin | Query p50 | Indexing |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`embeddinggemma-300m` (ค่าเริ่มต้น)** | **768 (2K)** | **315 MB** | **93.8%** | **100.0%** | **96.7%** | **100.0% (100%)** | **92.0%** | **85.0%** | **+0.126** | **77.7 ms** | **6.1 /s** |
| `embeddinggemma-300m` (MRL-384d) | 384 (2K) | 315 MB | 91.3% | 96.3% | 94.5% | 96.7% (94.7%) | 92.0% | 80.0% | +0.108 | 77.7 ms | 6.1 /s |
| `Xenova/bge-m3` | 1024 (8K) | 560 MB | 90.0% | 95.0% | 92.8% | 96.7% (94.7%) | 92.0% | 75.0% | +0.073 | 21.9 ms | 3.1 /s |
| `onnx-community/gte-multilingual-base` | 768 (8K) | 341 MB | 78.8% | 92.5% | 85.8% | 83.3% (84.2%) | 84.0% | 60.0% | +0.052 | 7.4 ms | 8.4 /s |
| `Snowflake/snowflake-arctic-embed-m-v2.0` | 768 (8K) | 313 MB | 76.3% | 86.3% | 83.1% | 86.7% (84.2%) | 80.0% | 50.0% | +0.070 | 7.9 ms | 4.3 /s |
| `Xenova/multilingual-e5-large` | 1024 (512) | 552 MB | 67.5% | 88.8% | 78.5% | 83.3% (73.7%) | 60.0% | 50.0% | +0.011 | 23.3 ms | 3.1 /s |
| `onnx-community/Qwen3-Embedding-0.6B-ONNX` | 1024 (32K) | 596 MB | 60.0% | 80.0% | 70.5% | 80.0% (68.4%) | 48.0% | 40.0% | +0.020 | 124.5 ms | 1.6 /s |
| `Xenova/multilingual-e5-base` | 768 (512) | 282 MB | 56.3% | 75.0% | 66.4% | 63.3% (52.6%) | 52.0% | 40.0% | +0.004 | 7.3 ms | 9.6 /s |
| `Xenova/multilingual-e5-small` (รุ่นเดิม) | 384 (512) | 129 MB | 55.0% | 73.8% | 65.9% | 70.0% (57.9%) | 52.0% | 30.0% | +0.001 | 3.2 ms | 19.7 /s |

### Boss harness ทั้ง 5 แบบ

| Boss | คำสั่งเปิดใช้งานหรือติดตั้ง |
|---|---|
| Claude Code | `claude --plugin-dir "$PWD/mods/claude-mod"` |
| Antigravity | `./mods/antigravity-mod/scripts/install-plugin.sh` |
| Codex | `./mods/codex-mod/scripts/install-plugin.sh` |
| Pi | `./mods/pi-mod/scripts/install-plugin.sh` |
| ZCode | `./mods/zcode-mod/scripts/install-plugin.sh` |

ไฟล์ต้นฉบับทั้งหมดรวมศูนย์อยู่ที่ `templates/` โดย `harnesses.json` กำหนดโปรไฟล์ของแต่ละ harness, `boss-policy.json` กำหนดนโยบายร่วม, `commands/` และ `skills/` เก็บแม่แบบคำสั่งและสกิล ส่วน `roleBandState.mjs` กำหนดตรรกะแถบสถานะบทบาทที่ใช้ร่วมกัน คำสั่ง `node scripts/render-harness.cjs` ใช้สร้างชุดไฟล์ของแต่ละ harness ลงใต้ `mods/` และ `scripts/boss_policy.py` สร้างพรอมต์นโยบายชุดเดียวกันฝั่ง Python (รวมถึงการอ่านค่าภาษาตอบกลับ `response_language`) จึงควรแก้ไขที่ `templates/` เสมอแทนการแก้ไฟล์ที่สร้างขึ้นแล้ว

## แอปเดสก์ท็อปแบบเนทีฟและการเข้าใช้งานระยะไกลผ่านอุโมงค์อัตโนมัติ

**SantaWork** ทำงานบนพอร์ตเริ่มต้น `19898` (`http://127.0.0.1:19898`, กำหนดผ่าน `SANTAWORK_PORT=19898`) เก็บไฟล์ตั้งค่าใช้งานจริงที่ `config/santawork.json` (สร้างเริ่มต้นอัตโนมัติจาก `config/santawork-default.json`) และเก็บข้อมูลสถานะทั้งหมดไว้ใน `~/.santawork/` (`SANTAWORK_HOME`) หลังเปิดใช้สภาพแวดล้อม Python แล้ว สามารถรัน `python3 dashboard/server.py` แล้วเปิดเบราว์เซอร์ที่ `http://127.0.0.1:19898` หรือใช้งานผ่านแอปเดสก์ท็อปได้ทันที

- **แอป macOS Native (`apps/macos/`):** สร้างแอปด้วย `./apps/macos/build-app.sh` แล้วเปิด `apps/macos/dist/SantaWork.app` ตัวแอปมาพร้อมไอคอนโรงงานของขวัญทรงมนตามมาตรฐาน macOS (squircle), ไอคอนถาดบนแถบเมนู (tray icon), เมนู Edit มาตรฐาน (`⌘C`/`⌘V`) และปุ่มคัดลอก **Mod Connect URL** บนแถบเครื่องมือ เมื่อกดปิดหน้าต่างหลัก แอปจะซ่อนตัวลงถาดเมนูโดยที่เซิร์ฟเวอร์ยังคงทำงานอยู่เบื้องหลัง คลิกไอคอนบนแถบเมนูเพื่อเปิดหน้าต่างกลับมา หรือเลือก **Quit SantaWork** เมื่อต้องการปิดการทำงานทั้งหมด
- **แอปข้ามแพลตฟอร์ม (`apps/desktop/` และ `apps/tauri/`):** รองรับการสร้างแพ็กเกจสำหรับ macOS, Windows และ Linux พร้อมเวิร์กโฟลว์ CI ที่ `apps/ci/build-desktop.yml`

สำหรับการเข้าใช้งานจากนอกสถานที่หรือบนโทรศัพท์มือถือ SantaWork ไม่ใช้แอปมือถือแยกหรือการตั้งค่าใบรับรองแบบเดิมอีกต่อไป แต่ให้เปิด WebView ของ Mission Control ผ่านระบบ **Automatic Remote Tunnel** ในหน้า **Settings (`#/settings`)** ซึ่งรองรับ 2 ผู้ให้บริการหลัก:

- **Tailscale Funnel:** ผูกบัญชีผ่านลิงก์เข้าสู่ระบบอัตโนมัติและรับ URL แบบ HTTPS พร้อมใช้งานได้ทันที
- **Cloudflare Tunnel:** รองรับทั้งโหมด `cloudflared` Quick Tunnel แบบสร้าง URL ชั่วคราวทันที (`*.trycloudflare.com`), การผูกบัญชี Cloudflare หรือการใส่ Zero-Trust token

เมื่อเปิด URL ระยะไกลจากเครื่องอื่น ระบบจะขอให้ยืนยันตัวตนด้วย `access_token` จาก `~/.santawork/server-auth.json` (ควรเปิด `require_token_remote` ไว้เสมอ และห้ามนำโทเคนไปใส่ใน URL หรือคอมมิตลง Git)

## Mission Control (7 Workspaces / 14 แท็บ)

หน้าจอ Mission Control ใช้ภาษาอังกฤษ (English UI) 100% และจัดระเบียบออกเป็น **7 พื้นที่ทำงาน (Workspaces) รวม 14 แท็บ**:

| พื้นที่ทำงาน | แท็บและเส้นทาง URL | หน้าที่หลัก |
|---|---|---|
| **1. Now** | `#/overview` | แสดงภาพรวมงานที่กำลังรัน งานค้าง และการแจ้งเตือนที่ต้องตัดสินใจ |
| **2. Chat** | `#/chat` | สนทนาผ่าน WebChat แนบไฟล์ เลือกโมเดลและระดับความพยายาม (effort) |
| **3. Runs** | `#/swarm` (**Live Ops**), `#/pipelines` (**Pipelines**), `#/agents` (**Agents & Mail**) | ติดตามเซสชันและการเรียกเครื่องมือสด ดูประวัติ DAG ย้อนหลังรายวัน จัดการจดหมายระหว่างเอเจนต์ และตั้งค่าการ์ด **`Default Pinned`** (`POST /api/pools/default-pinned`) |
| **4. Models** | `#/pool` (**Pools**), `#/providers` (**Custom Providers**) | เลือก Backend Harness (`pi`/`maki`) พร้อมกำหนดพาธ binary จัดการพูล `fast` และ `pinned` และตั้งค่าผู้ให้บริการ API ที่กำหนดเอง |
| **5. Network** | `#/network` | เชื่อมต่อเครื่องในเครือข่าย (เปลี่ยนชื่อจาก `Mesh`; ใช้ `/api/network/*`) และเลือกเครื่อง **Master** เพื่อแชร์บริการส่วนกลางบน CPU |
| **6. Settings** | `#/settings` (**General & Services**), `#/proxies` (**Proxy Pool**) | คัดลอก Mod Connection URLs ตั้งภาษาตอบกลับมนุษย์ เปิดอุโมงค์ระยะไกล ตั้งค่า Jev ดูแลดัชนีโค้ด/การจัดระเบียบความจำ และจัดการพร็อกซีรวมศูนย์ |
| **7. Brain** | `#/knowledge` (**Gate**), `#/memory` (**Memory**), `#/skills` (**Skills**), `#/codeindex` (**Index**) | ตรวจอนุมัติข้อเสนอใน Knowledge Gate ค้นหาความจำ จัดการคลังสกิลส่วนกลาง และดูแลโฟลเดอร์ดัชนีโค้ด |

### URL เชื่อมต่อม็อด (Mod Connection URLs)

ม็อด Boss เชื่อมต่อกับเซิร์ฟเวอร์ผ่านค่าจาก `<mod>/config/mod-connection.json`, `~/.santawork/mod-connection.json` (หรือไฟล์เฉพาะม็อด `~/.santawork/mods/<mod>.json` และ `mods/<mod>/santawork.config.json`) รวมถึงตัวแปรสภาพแวดล้อม `SANTAWORK_DASHBOARD_URL` คุณสามารถกดปุ่ม **Copy** เพื่อคัดลอก Local URL, LAN URL, Active Remote URL หรือคำสั่งติดตั้ง CLI ได้ในคลิกเดียวจากหน้า **Settings (`#/settings`)** หรือจากปุ่มบนแถบเครื่องมือของแอป macOS

ตรวจสอบหรือเปลี่ยนค่าจากเทอร์มินัลได้ด้วย `node mods/claude-mod/dist/index.js mod-config` (เติม `--mod <mod> --url <url> --token <tok>` เมื่อต้องการตั้งค่าม็อดอื่นโดยไม่ต้องรันสคริปต์ติดตั้งซ้ำ) ดู[ลำดับการเลือกค่า](docs/th/mods.md)

## พูลโมเดล Custom Providers, Proxy Pool และ Backend Harness

SantaWork แบ่งการเชื่อมต่อโมเดลออกเป็น 2 กลุ่มชัดเจน พร้อมแสดง **แถบสีแยกตามผู้ให้บริการและ Native CLI** (`--prov-color`) ในหน้า `#/pool` และ `#/providers` เพื่อให้จำแนกต้นทางของแต่ละโมเดลได้ทันที:

1. **กรณีเลือกโมเดลแบบ CLI (`agy`, `muse`, `claude` แบบ Subscription):** ระบบจะ **ครอบและเรียกใช้โปรแกรม CLI ของค่ายนั้นเพื่อสั่งงานโดยตรง** ตามบัญชีที่ล็อกอินไว้บนเครื่อง การเปลี่ยนค่า Backend Harness จึงไม่กระทบโมเดลแบบ CLI ทั้งสามตัวนี้
2. **กรณีเป็นโมเดลแบบ API — Custom Providers (`#/providers`) และ Proxy Pool (`#/proxies`):**
   - ระบบจะใช้ **`pi`** หรือ **`maki`** เป็น **worker harness** (`engine_policy.default_cli`, ค่าเริ่มต้นคือ `maki`) ในการขับเคลื่อนโมเดลแบบ API โดยเลือกและกำหนด **พาธไฟล์ binary ของ `Pi` และ `Maki`** (`engine_policy.cli_paths`) ได้โดยตรงในหน้า **Models → Pools (`#/pool`)** (ตัด `claude` ออกจากการเป็น harness สำหรับโมเดล API แต่ยังคงมี `claude` แบบ CLI subscription ในรายการโมเดลตามปกติ)
   - จัดการพร็อกซีแบบ HTTP, HTTPS และ SOCKS5 รวมศูนย์ไว้ที่หน้า **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`)**
   - ในหน้า **Models → Custom Providers (`#/providers`)** กรอกรหัสผู้ให้บริการ, Base URL, API key และรูปแบบ API (`openai-completions`, `openai-responses` หรือ `anthropic-messages`) เลือกผูกพร็อกซีจาก Proxy Pool ตามลำดับความสำคัญ (`proxy_ids`) เพื่อให้ระบบสลับสำรองอัตโนมัติ (failover) ผ่าน `/api/provider-gateway/<id>` กดปุ่ม **Refresh Model List** เพื่อดึงรายการโมเดลล่าสุด แล้วเลือก **Ignore / Include** (`ignored_models`) เพื่อซ่อนโมเดลที่ไม่ต้องการไม่ให้ไปแสดงในหน้า `#/pool` (โมเดลที่หายไปหลัง Refresh จะถูกถอดออกจาก Card และหน้า `#/pool` อัตโนมัติ และทุกครั้งที่กด **Refresh Model List** หรือ **Save provider** จะมี Dialog ถามเพื่อซิงก์รายการโมเดลที่ใช้งานทั้งหมดโดยไม่รวม `ignored_models` ไปยัง Backend Harness ที่เชื่อมต่ออยู่ทั้งหมด เช่น `Pi` / `Maki`)

ระบบตัดตัวกลางแบบเดิมออกทั้งหมด เหลือเพียง **2 โหมดพูล** ที่ชัดเจน:

| พูล | วิธีเลือกโมเดลใน `modelRouter.ts` | ระดับความพยายาม (effort) |
|---|---|---|
| `fast` | วนตามลำดับเท่ากันใน `mode_routes.fast.rotation` (ค่าเริ่มต้นประกอบด้วย `agy/gemini-4-hydrogen`, `claude/sonnet`, `muse/muse-wonder-1.0`) | `mode_routes.fast.effort` (ค่าเริ่มต้น `medium` ใน `santawork-default.json`) |
| `pinned` | สุ่มอย่างสม่ำเสมอภายในการ์ดงาน (`mode_routes.pinned.cards`) โดยหลีกเลี่ยงโมเดลที่เพิ่งล้มเหลวข้ามงานและ pipeline (เปิดใช้เสมอ เริ่มต้นด้วยการ์ด `general` เพียงใบเดียว: `agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet`, `muse/muse-wonder-1.0`) | กำหนดรายงานหรือระดับสเปก (ค่าเริ่มต้น `medium`) |

- **Default Pinned (`#/agents`):** ตัวเลือกการ์ดเริ่มต้นสำหรับเซสชัน Boss ที่เปิดจาก Agent Mail เปลี่ยนชื่อเป็น **`Default Pinned`** และย้ายไปอยู่ที่หน้า **Runs → Agents & Mail (`#/agents`)** (`POST /api/pools/default-pinned`)
- **Jev Auto-Picker (`#/settings`, `/api/jev`):** เมื่อเปิดใช้ Jev ในพูล `pinned` ระบบจะจำแนกหมวดงานจากการ์ดให้โดยอัตโนมัติ (ส่งเฉพาะชื่อเรื่อง พรอมต์ 500 ตัวอักษรแรก คำใบ้หมวดงาน และรายการชื่อ/คำอธิบายหมวดงาน) ตั้งค่าผู้ให้บริการ Jev ได้ในหน้า **Settings (`#/settings`)** โดยค่าเริ่มต้นคือ **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`, ใช้ `Authorization: Bearer public` หรือคีย์ที่กำหนดเอง) พร้อมตัวเลือก TypeSafe Cloud, Vercel AI Gateway, Custom URL และปุ่ม **Test Jev** เพื่อทดสอบทันที หาก Jev ตอบไม่ได้ ระบบจะถอยกลับไปใช้ `task.job > spec.job > default_job` โดยไม่ทำให้งานค้าง
- **ภาษาตอบกลับมนุษย์ (`Human Response Language` ใน `#/settings`):** เลือกภาษาที่ Boss ใช้สนทนากับผู้ใช้ผ่านเมนู dropdown `response_language` (ค่าเริ่มต้นคือ **`English`** และสามารถเปลี่ยนเป็นภาษาไทยหรือภาษาอื่นได้ตามต้องการ โดยไม่บังคับภาษาไทยตายตัวในพรอมต์อีกต่อไป)

## คำสั่งหลัก

เรียกใช้ผ่านคำสั่งของ Boss หรือสกิลในแต่ละ harness (ตัวอย่างด้านล่างเขียนในรูปแบบ `/santa`):

```text
/santa status
/santa pool
/santa rotate [fast]
/santa run <spec.json> [--mode fast|pinned] [--parallel N] [--after <pipelineId>] [--resume <pipelineId>]
/santa run --task "<prompt>"
/santa cancel <pipelineId> [--task <taskId>] --reason "<text>"
node mods/claude-mod/dist/index.js wait <pipelineId> [<pipelineId> ...]
```

- `status` แสดงสถานะฝูง worker ปัจจุบัน ส่วน `pool` แสดงพูลที่เปิดใช้ การ์ดงาน และสถานะ Jev มีเพียงพูล `fast` เท่านั้นที่มีลำดับคิวถัดไปให้หมุนข้ามด้วย `rotate`
- `run` รับไฟล์สเปกกราฟงานหรือพรอมต์เดี่ยว ใช้ `needs` ระบุความสามารถพิเศษที่งานต้องการ ใช้ `base` เพื่อแตก worktree ต่อจากคอมมิตสุดท้ายของงานต้นทาง และใช้ `provider` คู่กับ `model` เมื่อต้องการเจาะจงโมเดล พูล `pinned` เปิดทำงานอยู่เสมอ หากปิดพูล `fast` งานที่ขอ `fast` จะถูกส่งเข้า `pinned` แทนอัตโนมัติ
- `--after` รอให้ pipeline ก่อนหน้าจบก่อนเริ่ม ส่วน `--resume` ใช้สเปกเดิมเพื่อสร้าง pipeline ใหม่ที่ทำงานต่อใน worktree ที่ค้างอยู่ `cancel` หยุดงานทันทีโดยไม่ส่งต่อให้โมเดลอื่น และคำสั่ง `wait` ใช้รอผลลัพธ์จากเทอร์มินัลโดยไม่แก้ไขสถานะของ pipeline

## วิธีทำงานของ worker และวินัยการตรวจสอบ

- **แยกสภาพแวดล้อมและเน้นความเร็ว:** งาน `script_only` รันคำสั่งเชลล์โดยไม่ใช้โทเคน LLM ส่วนงาน `llm_worker` ได้รับ Git worktree แยกเป็นอิสระ พร้อมแนบผล `git status` และ `git diff` ขนาดจำกัดในรอบแรกเพื่อลดการเรียกเครื่องมือซ้ำ
- **ตรวจจับงานค้างและสลับโมเดลสำรอง (Relay Failover):** liveness watchdog คอยตรวจจับ worker ที่เงียบเกินเวลา หากงานค้างหรือเกิดข้อผิดพลาดที่กู้คืนได้ ตัวรันจะส่งสถานะ Git และเอาต์พุตท้ายสุดให้โมเดลถัดไปทำต่อใน worktree เดิม (สำหรับการส่งต่อในพูล `pinned` จะสุ่มเฉพาะโมเดลที่ยังไม่ได้ลองภายในการ์ดเดิมเท่านั้น)
- **ประหยัดโทเคนและคัดกรองความรู้:** ระบบดึงเฉพาะสกิลที่ตรงกับงานแบบ Just-in-Time (JIT) และใช้ Knowledge Gate คัดกรองความจำและสกิลที่เสนอใหม่ก่อนนำเข้าคลังหลัก
- **วินัยการตรวจสอบ (`verificationDiscipline`):** รันเฉพาะการตรวจสอบที่เกี่ยวข้องกับการแก้ไขจริง **ครั้งเดียวต่อโค้ดแต่ละรุ่น** (เช่น build/typecheck, unit/integration tests ที่ได้รับผลกระทบ และ lint) ข้ามชุดทดสอบที่ไม่เกี่ยวข้อง ข้ามการ build ใหม่เมื่อแก้เฉพาะเอกสาร และไม่สร้างขั้นตอนตรวจซ้ำหรือรายการ SHA-256 เกินความจำเป็นเว้นแต่ได้รับคำสั่งโดยตรง โดยอนุญาตให้รันซ้ำเฉพาะเมื่อโค้ดที่เกี่ยวข้องเปลี่ยน การตรวจล้มเหลว หรือหลักฐานยังไม่ครบถ้วน

## บริการส่วนกลาง Built-in บน CPU 100%

เซิร์ฟเวอร์ SantaWork รวมบริการส่วนกลางทั้งหมดไว้ในโปรเซสเดียวบน CPU ด้วย ONNX Runtime (`CPUExecutionProvider`, ดาวน์โหลดโมเดล `onnx-community/embeddinggemma-300m-ONNX` อัตโนมัติเมื่อใช้ครั้งแรก) และเก็บฐานข้อมูล SQLite WAL ไว้ที่ `~/.santawork/central/*.db` **โดยไม่มีไฟล์ `.plist` หรือบริการ `launchd` แยก ไม่ต้องใช้ GPU และไม่มีระบบแจ้งเตือน Telegram**

- **Worker-Memory + Knowledge Gate & Memory Reorganizer:** จัดเก็บความจำของโปรเจกต์และคัดกรองข้อเสนอใหม่ ในหน้า **Brain → Memory (`#/memory`)** สามารถกด **Reorganize Memory** เพื่อดูตัวอย่างการจัดระเบียบแบบ dry-run และกด **Apply Reorganize** เพื่อบันทึกจริงพร้อมสำรองสแนปช็อต ตั้งเวลาอัตโนมัติหรือกู้คืนสแนปช็อตได้ใน **Settings (`#/settings`)**
- **Skill-Resolver (`#/skills`):** จับคู่สกิลให้เหมาะกับงานแบบ JIT โดย **คลัง Central Skills เริ่มต้นว่างเปล่า (`0` skills, `0` injected stats)** และซิงก์เฉพาะเมื่อผู้ใช้สั่งแบบ opt-in เท่านั้น พร้อมปุ่ม **Clear Inject Stats** และ **Clear Central Skills** ในหน้า **Brain → Skills (`#/skills`)**
- **Code-Index & Watcher (`#/codeindex`):** ดัชนีค้นหาโครงสร้างสัญลักษณ์และความหมายของโค้ด เพิ่มโฟลเดอร์เฝ้าดูในหน้า **Brain → Index (`#/codeindex`)** หรือเปิด Auto-Add สำหรับโปรเจกต์ที่ใช้งานและกำหนดโฟลเดอร์รากสำหรับสแกนได้ใน **Settings (`#/settings`)**

## การอ่านค่าใหม่เมื่อแก้ไขการตั้งค่า

ไฟล์ใช้งานจริง `config/santawork.json` ไม่ถูกติดตามโดย Git และจะถูกสร้างเริ่มต้นจาก `config/santawork-default.json` เมื่อยังไม่มีไฟล์ สามารถแก้ไขผ่านหน้า **Models** / **Settings** หรือแก้ไฟล์โดยตรงได้

| การตั้งค่า | การเปลี่ยนแปลงมีผลเมื่อใด |
|---|---|
| `mode_routes.*`, `custom_providers`, `proxy_pool`, `jev` | `ModelRouter` ตรวจเวลาแก้ไขไฟล์ (`mtime`) อัตโนมัติเมื่อเลือกโมเดลหรือส่งต่องานครั้งถัดไป |
| `engine_policy.default_cli`, `engine_policy.cli_paths`, `engine_policy.cli_concurrency`, `engine_policy.build_cache` | อ่านค่าเมื่อเรียกใช้งาน การเปลี่ยน CLI ไม่กระทบ worker ที่กำลังรันอยู่ |
| `engine_policy.step_timeout_seconds` | อ่านเมื่อเริ่มโปรเซสตัวรัน มีผลในการสั่ง `/santa run` รอบถัดไป |

หน้าตั้งค่าพูลบันทึกไฟล์แบบอะตอมิกพร้อมตรวจแฮชเดิม หากพบ **409 Conflict** แสดงว่าไฟล์ถูกแก้ไขจากที่อื่นหลังเปิดหน้าค้างไว้ ให้คัดลอกสิ่งที่แก้ไว้ โหลดหน้าใหม่ แล้วนำกลับมาบันทึกอีกครั้ง

## SantaWork Network และการเลือกเครื่อง Master

1. เปิดหน้า **Network (`#/network`)** บนเครื่องแรก ตั้งค่าที่อยู่ที่เครื่องอื่นเข้าถึงได้ แล้วกดสร้าง **Invite Token** เพื่อส่งให้เครื่องที่จะเข้าร่วมเป็นการส่วนตัว
2. บนเครื่องที่สอง เปิด `#/network` แล้วเข้าร่วมด้วย URL ของเครื่องแรกและ Invite Token ระบบจะจับคู่และตั้งค่าทั้ง Agent Mail และบริการส่วนกลางให้อัตโนมัติ (Invite Token นี้เป็นคนละตัวกับ `access_token` สำหรับเข้าสู่ระบบ WebView)
3. เลือกเครื่องที่จะทำหน้าที่เป็น **Master** เพื่อแชร์บริการประมวลผล Central CPU ได้ตลอดเวลาผ่านหน้า `#/network` (`/api/network/*`) หรือผ่าน CLI ด้วยคำสั่ง `node mods/claude-mod/dist/index.js network set-master <node_id>` (ดูรายการโหนดด้วย `network peers` โดย CLI ยังคงรองรับคำสั่งเดิม `mesh` เป็น alias เพื่อความเข้ากันได้) เครื่องสมาชิกจะส่งคำขอบริการส่วนกลางไปยัง CPU ของ Master และคืนหน่วยความจำ embedder ในเครื่องตัวเองทันที ขณะที่ตัวเฝ้าดูโฟลเดอร์ดัชนีโค้ดยังคงอ่านไฟล์จากพาธในเครื่องเจ้าของไฟล์ตามเดิม

## การทดสอบ

หลัง build แกนกลางแล้ว ให้เลือกเฉพาะชุดทดสอบที่เกี่ยวข้องกับการเปลี่ยนแปลง สำหรับชุดทดสอบ Python ให้สร้าง `.venv` และติดตั้ง `pytest` ครั้งแรกครั้งเดียว

```sh
(cd mods/claude-mod && npm test)
node --test tests/*.test.js
.venv/bin/python -m pytest tests/ -q
node scripts/render-harness.cjs --check
node mods/antigravity-mod/test/test_adapter.cjs
node mods/codex-mod/test/test_adapter.cjs
node mods/pi-mod/test/test_adapter.cjs
node mods/zcode-mod/test/test_adapter.cjs
```

## โครงสร้างโปรเจกต์

```text
SantaWork/
├── apps/
│   ├── ci/build-desktop.yml
│   ├── desktop/
│   ├── macos/
│   └── tauri/
├── .claude-plugin/
├── blueprint/
├── config/
│   └── santawork-default.json
├── dashboard/
│   ├── central/
│   ├── server.py
│   └── v2/
│       └── static/tabs/
├── docs/
│   ├── images/
│   └── th/
├── mods/
│   ├── antigravity-mod/
│   ├── claude-mod/src/supervisor/
│   ├── codex-mod/
│   ├── pi-mod/
│   └── zcode-mod/
├── scripts/
├── services/
│   ├── code-index/
│   ├── skill-resolver/
│   └── worker-memory/
├── templates/
│   ├── commands/
│   └── skills/
└── tests/
```

## สารบัญเอกสาร

สารบัญนี้เชื่อมไปยังคู่มือภาษาไทยใน `docs/th/` โดยตรง ดูฉบับภาษาอังกฤษได้ที่ [English](README.md)

- [รวม Boss harness](docs/th/mods.md)
- [Claude Code](docs/th/mods/claude-mod.md)
- [Antigravity](docs/th/mods/antigravity-mod.md)
- [Codex](docs/th/mods/codex-mod.md)
- [Pi](docs/th/mods/pi-mod.md)
- [ZCode](docs/th/mods/zcode-mod.md)
- [โหมดเซสชันและพูล](docs/th/modes.md)
- [แบ็กเอนด์ของ worker](docs/th/backends.md)
- [จดหมายระหว่างเอเจนต์](docs/th/agent-bus.md)
- [เอเจนต์ย่อยของ worker](docs/th/worker-subagents.md)
- [การออกแบบ Knowledge Gate](docs/th/knowledge-gate-design.md)
- [แดชบอร์ด Mission Control](docs/th/dashboard-v2.md)
- [แผนผังสถาปัตยกรรม](docs/th/blueprint.md)
- [บริการส่วนกลาง](docs/th/services.md)
- [ดัชนีโค้ด](docs/th/services-code-index.md)

## สัญญาอนุญาต (License)

เผยแพร่ภายใต้สัญญาอนุญาต [MIT License](LICENSE)
