# SantaWork Mission Control — Dashboard v3

> 🌐 **ภาษา:** [English](../../dashboard/v2/README.md) | **ภาษาไทย**

ซอร์สโค้ดส่วนหน้ายังคงอยู่ในโฟลเดอร์ `dashboard/v2/` และใช้ JavaScript API ชื่อ `V2` เช่นเดิม โดยโครงสร้างหน้าจอหลักเป็นรุ่น **v3** (`V2.version === "3.0"`) และใช้ภาษาอังกฤษทั้งระบบ (100% English UI) ดูวิธีติดตั้งและคำสั่ง CLI ได้ใน [คู่มือหลัก](../../README.th.md)

## เปิด Mission Control และแอปเดสก์ท็อป

จากโฟลเดอร์รากของโปรเจกต์ ให้เริ่มเซิร์ฟเวอร์ SantaWork แล้วเปิด `http://127.0.0.1:19898` (`SANTAWORK_PORT=19898`) ในเบราว์เซอร์ หรือใช้งานผ่านแอปเดสก์ท็อป

```sh
python3 dashboard/server.py
```

- **เซิร์ฟเวอร์หลัก (`dashboard/server.py`):** ให้บริการไฟล์หน้าเว็บที่ `/`, API แดชบอร์ดที่ `/api/*` และบริการส่วนกลางบน CPU ที่ `/api/central/*` ในโปรเซสเดียว (เก็บข้อมูลใน `~/.santawork/` หรือ `SANTAWORK_HOME`) โดยไม่ต้อง build ส่วนหน้าและไม่ต้องติดตั้งบริการ `launchd` แยก
- **แอป macOS Native (`apps/macos/`):** สร้างด้วย `./apps/macos/build-app.sh` ได้ไฟล์ `apps/macos/dist/SantaWork.app` พร้อมไอคอนโรงงานของขวัญทรงมน (squircle), ไอคอนถาดเมนู (tray icon), เมนู Edit (`⌘C`/`⌘V`) และปุ่มคัดลอก **Mod Connect URL** บนแถบเครื่องมือ เมื่อปิดหน้าต่างหลัก แอปจะซ่อนลงถาดเมนูและรันเซิร์ฟเวอร์พื้นหลังต่อไป
- **แอปข้ามแพลตฟอร์มและการเข้าใช้งานระยะไกล:** มีแพ็กเกจสำหรับ macOS/Windows/Linux ใน `apps/desktop/` และ `apps/tauri/` (CI ที่ `apps/ci/build-desktop.yml`) ส่วนการใช้งานจากระยะไกลหรือบนมือถือให้เปิดผ่านระบบ **Automatic Remote Tunnel** ในหน้า **Settings (`#/settings`)** ซึ่งรองรับ **Tailscale Funnel** และ **Cloudflare Tunnel** (`cloudflared` Quick Tunnel `*.trycloudflare.com`, ผูกบัญชี หรือใส่ Zero-Trust token) โดยเข้าสู่ระบบด้วย `access_token` จาก `~/.santawork/server-auth.json`

## พื้นที่ทำงานทั้ง 7 (7 Workspaces / 14 แท็บ)

| พื้นที่ทำงาน | เส้นทาง URL และแท็บย่อย | ใช้ทำอะไร |
|---|---|---|
| **1. Now** | `#/now` → `#/overview` | ดูงานที่กำลังทำ งานค้าง การแจ้งเตือนลูป และเรื่องที่รอการตัดสินใจ |
| **2. Chat** | `#/chat` | เริ่มหรือเปิดบทสนทนา WebChat เดิม แนบไฟล์ เลือกโมเดลและตั้งค่า effort |
| **3. Runs** | `#/swarm` (**Live Ops**), `#/pipelines` (**Pipelines**), `#/agents` (**Agents & Mail**) | เปิด **Live Ops** เพื่อดูเซสชันและการเรียกเครื่องมือสดหรือหยุดงานค้าง ดูประวัติรายวันและกราฟ DAG ใน **Pipelines** และจัดการจดหมายข้ามเซสชันพร้อมตั้งค่าการ์ด **`Default Pinned`** (`POST /api/pools/default-pinned`) ใน **Agents & Mail** |
| **4. Models** | `#/pool` (**Pools**), `#/providers` (**Custom Providers**) | เลือก Backend Harness (`pi`/`maki`) พร้อมแก้ไขพาธ binary จัดการพูล `fast` และ `pinned` และตั้งค่าผู้ให้บริการ API ที่กำหนดเองพร้อมดึง/ซ่อนรายการโมเดล |
| **5. Network** | `#/network` | จัดการเครือข่ายหลายเครื่อง (เปลี่ยนชื่อจาก `Mesh`; ใช้ `/api/network/*` และรองรับ alias `#/mesh`) สร้าง Invite Token และเลือกเครื่อง **Master** เพื่อแชร์บริการ Central CPU |
| **6. Settings** | `#/settings` (**General & Services**), `#/proxies` (**Proxy Pool**) | คัดลอก Mod Connection URLs ตั้งภาษาตอบกลับมนุษย์ (`Human Response Language`) จัดการอุโมงค์ระยะไกล ตั้งค่า Jev Auto-Picker ตั้งค่าเฝ้าดูดัชนีโค้ด/จัดระเบียบความจำ และจัดการพร็อกซีรวมศูนย์ |
| **7. Brain** | `#/knowledge` (**Gate**), `#/memory` (**Memory**), `#/skills` (**Skills**), `#/codeindex` (**Index**) | ตรวจอนุมัติข้อเสนอใน **Gate** ค้นหาและจัดระเบียบความจำใน **Memory** จัดการคลังสกิลส่วนกลางใน **Skills** และดูแลโฟลเดอร์ที่ทำดัชนีใน **Index** |

พื้นที่ทำงานที่มีหลายแท็บ (**Runs**, **Models**, **Settings** และ **Brain**) จะแสดงแถบนำทางย่อยด้านบน ช่องค้นหาส่วนกลาง (`?q=`) จะซ่อนอัตโนมัติในหน้าที่ไม่ได้ใช้ตัวกรองข้อความส่วนกลาง เช่น Overview, Chat, Pipelines, Custom Providers, Network, Settings และ Proxy Pool

- **เดสก์ท็อป:** ย่อแถบด้านข้างให้เหลือเฉพาะไอคอนได้ โดยเบราว์เซอร์จำค่าไว้ใน `santa.v3.rail`
- **มือถือ:** เมื่อหน้าจอกว้างน้อยกว่า 900 พิกเซล แถบนำทางด้านล่างจะแสดงพื้นที่ทำงานทั้ง 7 และซ่อนอัตโนมัติเมื่อเปิดแป้นพิมพ์ เมื่ออยู่ในโหมดแชตเต็มจอ หรือเมื่อหน้าจอสูงไม่เกิน 500 พิกเซล
- **เมนูคำสั่งด่วน (Command Palette):** กด **Cmd+K** หรือ **Ctrl+K** (หรือปุ่มบนแถบหัวเว็บ) เพื่อกระโดดไปยังแท็บหรือพื้นที่ทำงานใดก็ได้ เริ่มแชตใหม่ สลับธีมสี หรือย่อ/ขยายแถบด้านข้าง

## ตัวอย่างหน้าจอหลัก

![Live Ops Swarm](../images/live-ops-swarm.png)

![Model Pools & Pi/Maki API Harness](../images/model-pools.png)

![Custom Providers & Proxy Mapping](../images/custom-providers.png)

![Network & Master Election](../images/network-master.png)

![Agents & Cross-Machine Mail](../images/agents-mail.png)

![Settings — Mod Connect URLs, Auto-Tunnel & Jev](../images/settings-jev-tunnel.png)

## การตั้งค่า Models, Custom Providers, Proxy Pool และ Settings

- **Backend Worker Harness และพาธ Binary (`#/pool`):** หน้า **Models → Pools** บันทึกค่าลงใน `config/santawork.json` (คืนค่าเริ่มต้นจาก `config/santawork-default.json`) โดย `engine_policy.default_cli` รองรับเฉพาะ **`pi`** และ **`maki`** (ค่าเริ่มต้น `maki`) สำหรับรันโมเดลจาก Custom Providers พร้อมช่องแก้ไข **พาธไฟล์ binary ของ `Pi` และ `Maki`** (`engine_policy.cli_paths`) ได้โดยตรง ส่วนโมเดลที่ใช้สิทธิ์สมาชิก (`agy`, `muse` และ `claude`) จะเรียกใช้ CLI ของตัวเองเสมอ (ใน WebChat ยังสามารถเปิดเซสชันสนทนาและใช้บริบทจาก Code Index, JIT Skills และ Worker Memory ได้ครบถ้วน)
- **แถบสีแยกผู้ให้บริการ (`--prov-color`):** ทั้งในหน้า `#/pool` และ `#/providers` จะแสดงแถบสีประจำตัวแยกตามผู้ให้บริการและ Native CLI (`agy`, `muse`, `claude` และ Custom Provider แต่ละราย)
- **พูลโมเดลทั้งสองโหมด (`#/pool`) และ `Default Pinned` (`#/agents`):**

| พูล | วิธีส่งงาน |
|---|---|
| `fast` | วนตามลำดับ (`mode_routes.fast.rotation`) ค่าเริ่มต้นมีเฉพาะโมเดลสิทธิ์สมาชิกของ `agy`, `muse` และ `claude` ใช้ระดับความพยายามตาม `mode_routes.fast.effort` (ค่าเริ่มต้น `medium`) |
| `pinned` | ชื่องานชี้ไปยังการ์ดงาน (`mode_routes.pinned.cards` เริ่มต้นมีการ์ด `general` เพียงใบเดียว) เปิดใช้ตลอดเวลา สุ่มโมเดลในกลุ่มอย่างสม่ำเสมอโดยหลีกเลี่ยงโมเดลที่เพิ่งล้มเหลว และส่งต่อเฉพาะโมเดลที่ยังไม่ได้ลองในการ์ดเดิม (ไม่มีพูล `normal` / `shared_pool` อีกต่อไป) |

  ตัวเลือกการ์ดเริ่มต้นสำหรับเซสชัน Boss ของ Agent Mail เปลี่ยนชื่อเป็น **`Default Pinned`** และย้ายไปอยู่ที่หน้า **Runs → Agents & Mail (`#/agents`)** (`POST /api/pools/default-pinned`)

- **Proxy Pool (`#/proxies`) และ Custom Providers (`#/providers`):**
  - เพิ่มและทดสอบพร็อกซี HTTP, HTTPS หรือ SOCKS5 รวมศูนย์ไว้ใน **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`)**
  - ใน **Models → Custom Providers (`#/providers`, `/api/providers*`)** เลือกผูกพร็อกซีเป็นลำดับ (`proxy_ids`) พร้อมระบบสลับสำรองอัตโนมัติ (failover) ผ่าน `/api/provider-gateway/<id>` กดปุ่ม **Refresh Model List** เพื่อดึงรายการโมเดลล่าสุดจากปลายทาง และกด **Ignore / Include** (`ignored_models`) เพื่อซ่อนโมเดลที่ไม่ต้องการไม่ให้ไปปะปนในหน้า `#/pool`
- **General & Services (`#/settings`) และ Brain (`#/skills`):**
  - **Mod Connection URLs:** คัดลอก URL เชื่อมต่อ (`<mod>/config/mod-connection.json`, `~/.santawork/mod-connection.json`, `SANTAWORK_DASHBOARD_URL`) ได้ในคลิกเดียว
  - **Human Response Language:** เมนู dropdown `response_language` (ค่าเริ่มต้น **`English`** เลือกเปลี่ยนเป็นภาษาไทยหรือกำหนดภาษาเองได้)
  - **Jev Auto-Picker (`/api/jev`):** ค่าเริ่มต้นคือ **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`, `Authorization: Bearer public` หรือคีย์ที่กำหนดเอง) พร้อมตัวเลือก TypeSafe Cloud, Vercel AI Gateway, Custom URL และปุ่ม **Test Jev**
  - **Central Skills (`#/skills`):** คลังสกิลส่วนกลางเริ่มต้นว่างเปล่า (`0` skills, `0` injected stats, ซิงก์แบบ opt-in เท่านั้น) พร้อมปุ่ม **Clear Inject Stats** และ **Clear Central Skills**
- **การบันทึกและการตรวจชนกันของไฟล์:** หากไฟล์ `config/santawork.json` ถูกแก้ไขจากภายนอกหลังเปิดหน้าค้างไว้ ระบบจะแจ้ง **409 Conflict** ให้สำรองค่าที่แก้ โหลดหน้าใหม่ แล้วบันทึกอีกครั้ง การกดคืนค่าเริ่มต้นจะอ้างอิงจาก `config/santawork-default.json`

## เปิดเซิร์ฟเวอร์ตัวอย่างแยกต่างหาก (ไม่บังคับ)

เปิดเซิร์ฟเวอร์หลักบนพอร์ต `19898` ทิ้งไว้ แล้วเปิดอีกเทอร์มินัลเพื่อรันเซิร์ฟเวอร์ตัวอย่างที่ใช้เฉพาะไลบรารีมาตรฐานของ Python บน `127.0.0.1:19890` หรือชี้ไปยังปลายทางที่กำหนดเอง:

```sh
python3 dashboard/v2/serve_v2.py
```

```sh
SANTA_V2_PORT=19900 SANTA_V2_UPSTREAM=http://127.0.0.1:19898 python3 dashboard/v2/serve_v2.py
```

**ข้อควรจำ:** เซิร์ฟเวอร์ตัวอย่างไม่ใช่สภาพแวดล้อมจำลองที่แยกข้อมูล เพราะทุกคำขอเขียนข้อมูลที่ `/api/*` จะถูกส่งต่อไปยังเซิร์ฟเวอร์ปลายทางจริง การบันทึกพูลหรือสั่งหยุด worker จึงมีผลกับระบบจริงทันที

- ไฟล์หน้าเว็บเสิร์ฟจาก `dashboard/v2/static/` พร้อม `Cache-Control: no-cache` พาธที่พยายามออกนอกโฟลเดอร์จะได้รหัส **403** และเซิร์ฟเวอร์ทั้งสองรองรับ `/v2api/agent_log` สำหรับเปิดดูบันทึกบทสนทนาในเครื่อง
- พร็อกซีส่งต่อเมธอด พารามิเตอร์ และเนื้อหาคำขอ (รวมถึงข้อมูลไบนารี) พร้อมตรวจต้นทางของคำขอเขียนข้อมูลก่อนปรับหัว `Origin` ให้ตรงกับปลายทาง หากเชื่อมต่อปลายทางไม่ได้จะตอบ **502** (เวลารอสูงสุด 120 วินาที)

## การเพิ่มแท็บใหม่

ยึดตาม [ข้อกำหนดหน้าจอ v3](../../dashboard/v2/DESIGN.md) โดยอ้างอิงพาธเทียบจากโฟลเดอร์ `dashboard/v2/` ดังนี้

1. สร้างไฟล์ `static/tabs/<id>.js` และสไตล์เฉพาะแท็บใน `static/tabs/<id>.css` แล้วโหลดจาก `static/index.html` (วางสคริปต์ต่อท้าย `static/app.js`) โดยใช้ตัวแปรสีธีมสว่างและมืดจาก `static/base.css`
2. ลงทะเบียนด้วย `V2.register` พร้อมระบุ `id`, `title`, `group`, `purpose` และ `mount(el, ctx)` (เสริม `keys`, `navMeta` หรือ `unmount` ได้ตามต้องการ) เพื่อเปิดเส้นทาง `#/<id>` หากต้องการจัดเข้าเป็นแท็บย่อยในหนึ่งใน 7 พื้นที่ทำงานหลัก ให้เพิ่มรหัสแท็บใน `WORKSPACES` และ `SUB_LABELS` ใน `static/app.js`
3. จัดการพารามิเตอร์ใน URL ผ่าน `ctx.params` และ `ctx.setParams` เรียก API ผ่าน `V2.api.get`, `post` หรือ `send` และใช้ `ctx.poll` เพื่อหยุดดึงข้อมูลชั่วคราวเมื่อแท็บถูกซ่อนพร้อมหน่วงเวลาเมื่อเกิดข้อผิดพลาด แล้วอัปเดตสถานะความสดของข้อมูลด้วย `ctx.setFreshness`
4. ใช้ `V2.ui` แสดงสถานะกำลังโหลด ว่างเปล่า หรือเกิดข้อผิดพลาด ใช้ `V2.fmt` จัดรูปแบบตัวเลข/เวลา ใช้ `V2.esc` ป้องกันอักขระพิเศษใน HTML และเรียก `ctx.confirm` ก่อนทำงานที่ลบหรือเขียนทับข้อมูลสำคัญเสมอ

## การทดสอบเซิร์ฟเวอร์ตัวอย่าง

เมื่อติดตั้ง `pytest` ในสภาพแวดล้อม `.venv` แล้ว ให้รันคำสั่งต่อไปนี้จากโฟลเดอร์รากของโปรเจกต์:

```sh
.venv/bin/python -m pytest tests/test_dashboard_v2_serve.py -q
```
