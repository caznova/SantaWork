# Claude Swarm Subagents

> 🌐 **ภาษา:** [English](../worker-subagents.md) | **ภาษาไทย**

> **หมายเหตุขอบเขต:** เอกสารนี้ครอบคลุมการจำกัดขอบเขต subagent ของ swarm worker ที่รันผ่าน **Claude CLI แบบสิทธิ์สมาชิก (`provider: "claude"`) เท่านั้น** สำหรับ Backend Worker Harness ของผู้ให้บริการ API ที่กำหนดเอง (`engine_policy.default_cli` ซึ่งรองรับเฉพาะ `pi` และ `maki`) รวมถึง Native CLI ตัวอื่น (`agy` และ `muse`) ดูรายละเอียดได้ที่ [backends.md](backends.md) — โดย `maki` ปิดเครื่องมือ subagent `task*` ทั้งหมดในโหมด headless worker ส่วน `pi`, `agy` และ `muse` ไม่มี subagent scoping hook ของ SantaWork

Worker ที่รันด้วย Claude CLI (`claude/opus`, `claude/sonnet`, `claude/haiku` ฯลฯ) ยังคงใช้งานเครื่องมือ `Agent`/`Task` และการเลือกโมเดลสำหรับ subagent ภายในตัวของ Claude Code ได้ตามปกติ แต่เนื่องจาก worker แต่ละตัวรันอยู่ภายใน task worktree แยกของตัวเองอยู่แล้ว หาก subagent ส่งค่า `isolation: "worktree"` ซ้อนเข้าไปอีก Claude Code จะปฏิเสธการเขียนไฟล์และคำสั่ง Git ที่ชี้มายัง task worktree หลัก แม้จะรันภายใต้ `--permission-mode bypassPermissions` ก็ตาม (เนื่องจากกลไกป้องกันการเขียนข้าม worktree ภายในตัวของ Claude Code เอง ไม่ใช่ OS sandbox)

ด้วยเหตุนี้ ตัวรันของ SantaWork จึงส่ง `--settings` แบบเฉพาะเซสชันพร้อม `PreToolUse` hook แบบ synchronous สำหรับตัวจับคู่ `Agent|Task` (`timeout: 5`, `onFailure: "block"`, Claude Code 2.1.295 ขึ้นไป) โดย `workerSubagents.js` (`mods/claude-mod/src/supervisor/workerSubagents.ts`) จะตัดฟิลด์ `isolation` ออก บังคับ `run_in_background: false` และแนบ `additionalContext` เพื่อกำชับให้ subagent ทำงานร่วมกันบน task worktree เดิม ทั้งนี้ hook จะคืนค่าเป็น `updatedInput` ไม่ใช่คำสั่งอนุญาต (`allow`) โดยตรง ดังนั้นกฎปฏิเสธ (deny rules) และ hook อื่น ๆ จึงยังคงทำงานตามปกติ หากข้อมูลขาเข้าของ hook ผิดรูปแบบ โปรเซสจะจบด้วยรหัสออก `2` โดยไม่แก้ไขไฟล์ตั้งค่าของผู้ใช้ รายการอนุญาตของ sandbox หรือข้อมูลรับรองใด ๆ และไม่ควรใช้นิยาม custom agent ที่บังคับเปิด isolation เอง ให้ใช้ agent มาตรฐานในตัวอย่าง `general-purpose` หรือ `Explore` ซึ่งเป็นเส้นทางที่ผ่านการยืนยันแล้ว

เครื่องมือ `EnterWorktree`, `ExitWorktree` และ `Workflow` ถูกปิดผ่าน `--disallowedTools` และพรอมต์ของ worker กำหนดให้แบ่งขอบเขตไฟล์ที่มอบหมายไม่ให้ทับซ้อนกัน พร้อมรายงานปัญหาที่ติดขัดเพียงครั้งเดียวแทนการสั่งเขียนไฟล์ที่ถูกปฏิเสธซ้ำไปมา ค่าเริ่มต้นของระบบใช้เพดานเวลาจริง (`idleTimeoutMinutes` และ `maxDurationMinutes`) กำกับทั้ง subagent ที่กำลังทำงานและทุกรอบการส่งต่อ (relay) ส่วนเพดานจำนวนเทิร์นต่อรอบ (`--max-turns <N>`) สามารถเลือกเปิดใช้แบบ opt-in ผ่านฟิลด์ `maxTurns` ในสเปกงานหรือตัวแปร `SANTA_WORKER_MAX_TURNS` (นับต่อรอบการรัน ไม่ใช่งบรวมทั้ง pipeline) เพื่อป้องกันลูปการสั่งงานย่อยที่โต้ตอบไปมาไม่รู้จบจนหลุดจากการตรวจจับของ idle watchdog

ผ่านการตรวจสอบการทำงานจริงบน macOS กับ Claude Code 2.1.301 ด้วย `workerLaunch`, โมเดลระดับ Haiku ที่ effort `low` และ linked Git worktree ชั่วคราว:

- ตัวรันแบบเดิม + `Agent` ที่เปิด isolation: ถูกตัวป้องกันการเขียนข้าม worktree ของ Claude Code ปฏิเสธ และไม่มีไฟล์ถูก stage
- ตัวรันปัจจุบันพร้อม hook: subagent สามารถเรียก `Write` และ `git add` ลงใน task worktree ได้สำเร็จ
- การทดสอบเชิงรุก (adversarial probe) โดยตัดคำแนะนำนำหน้าออกและบังคับส่ง `isolation`: hook ยังคงตัดฟิลด์และจำกัดขอบเขต subagent ให้อยู่ใน task worktree ได้ถูกต้อง โดยเหลือเพียงโฟลเดอร์หลักกับ task worktree เท่านั้น และไฟล์ `proof.txt` ถูก stage เรียบร้อย

ชุดทดสอบ `tests/worker_subagents.test.js` ตรวจสอบทั้งอาร์กิวเมนต์ตอนเรียกโปรเซสจริงและทดสอบรันไฟล์ hook ที่คอมไพล์แล้วผ่าน `stdin` โดยไม่ต้องเชื่อมต่อเครือข่ายหรือใช้โควตาเรียกโมเดลจริงในขั้นตอน CI ออฟไลน์
