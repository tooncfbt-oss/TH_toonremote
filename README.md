# TH Toon Remote

ส่วนเสริมสำหรับ NVDA ใช้ควบคุมคอมพิวเตอร์อีกเครื่องระยะไกล พร้อมเสียงพูดคุยสองทางผ่านไมโครโฟน คลิปบอร์ด และรับส่งไฟล์ขนาดใหญ่

## จุดเด่น
- **Hybrid Relay + P2P:** เชื่อมต่อผ่าน Cloudflare WSS (พอร์ต 443) และอัปเกรดเป็น P2P ตรงผ่าน `libdatachannel` ทั้ง 3 ช่อง (Control, Voice, File) พร้อมสลับกลับ WSS อัตโนมัติเมื่อเครือข่ายไม่รองรับ
- **คุยไมโครโฟนสองทาง E2EE:** ใช้ Opus 48 kHz เข้ารหัส AES-256-GCM พร้อมโหมดเสียงสำรอง G.711 u-law ในตัวสำหรับเครื่อง Windows 11 ที่เปิด Smart App Control
- **รับส่งไฟล์สูงสุด 5 GB:** เข้ารหัส AES-256-GCM ตั้งแต่ต้นทางถึงปลายทาง แจ้งความคืบหน้าและรองรับการยกเลิก
- **ภาษาไทยเป็นค่าเริ่มต้น:** รองรับคีย์บอร์ดและโปรแกรมอ่านหน้าจอเต็มรูปแบบ เปลี่ยนเป็นภาษาอังกฤษได้ในหน้าตั้งค่า และมีระบบตรวจหาอัปเดตอัตโนมัติ

## ดาวน์โหลดไฟล์ติดตั้ง (.nvda-addon)
- **NVDA 2026.1 ขึ้นไป (64 บิต):** [TH_toonremote.nvda-addon](https://th-toonremote-relay.toon-nsw.workers.dev/updates/TH_toonremote.nvda-addon)
- **NVDA 2024.1 ถึง 2025.3 (32 บิต):** [TH_toonremote-nvda2024.nvda-addon](https://th-toonremote-relay.toon-nsw.workers.dev/updates/TH_toonremote-nvda2024.nvda-addon)

## การทดสอบ (Unit Tests)
```powershell
python -m unittest discover -s tests -v
```

## สัญญาอนุญาต (Licenses & Attributions)
- **TH Toon Remote:** GNU General Public License Version 2 (`GPLv2`) ดัดแปลงจากโค้ด Remote Access ของ NVDA 2025.1 © 2015–2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton และผู้ร่วมพัฒนา — ดูรายละเอียดในไฟล์ `COPYING`
- **เครดิตต้นทางและแรงบันดาลใจ:** พัฒนาต่อยอดโครงสร้างส่วนเสริม รวมถึงแนวคิดการคุยไมโครโฟนสองทางและการรับส่งไฟล์ใน NVDA จาก **oabiRemote** ([oabi.net](https://oabi.net)) ภายใต้สัญญาอนุญาต GPLv2 โดย TH Toon Remote เป็นส่วนเสริมที่พัฒนาแยกอิสระ ใช้เซิร์ฟเวอร์ Cloudflare Relay และระบบ P2P ของตนเอง ไม่ได้ใช้เซิร์ฟเวอร์ของ oabi.net และไม่มีความเกี่ยวข้องอย่างเป็นทางการกับ oabi.net
- **ไฟล์ DLL ในแพ็กเกจติดตั้ง:** รวมเข้ามาตามข้อยกเว้น *Non-GPL Components in Plugins and Drivers* ของ NVDA
  - **libdatachannel** (`0.25.0`, commit `d4c176b25052`): MPL-2.0 (`lib/COPYING.datachannel`)
  - **libjuice** (`1.7.6`, commit `9924b454794e`): MPL-2.0 (`lib/COPYING.libjuice`)
  - **usrsctp** (commit `b80710d09ae9`): BSD 3-Clause (`lib/COPYING.usrsctp`)
  - **plog** (`1.1.10`, commit `94899e0b926a`): MIT License (`lib/COPYING.plog`)
  - **Opus / libopus** (commit `4e56a2e24403`): BSD 3-Clause (`lib/COPYING.opus`)
  - **OpenSSL 3.6.5** (เฉพาะแพ็กเกจ 64 บิต): Apache License 2.0 (`lib/COPYING.openssl`)
  - **Mbed TLS 3.6.4** (เฉพาะแพ็กเกจ 32 บิต): ใช้ภายใต้ GPL-2.0-or-later (`lib/x86/COPYING.mbedtls`)
