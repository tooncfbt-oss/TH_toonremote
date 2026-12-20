# Third-Party Components & Licenses

TH Toon Remote is licensed under **GNU General Public License Version 2 (GPLv2)** (see [`COPYING`](COPYING)).

**Attribution & Inspiration:** Adapted in part from the add-on architecture and inspired by the integrated two-way voice chat and file transfer workflow of **oabiRemote** ([oabi.net](https://oabi.net)) under GPLv2. TH Toon Remote is an independent project using its own Cloudflare Relay and P2P backend; it does not use oabi.net servers and is not officially affiliated with oabi.net.

Compiled native DLLs in `lib/` are bundled under NVDA's *Non-GPL Components in Plugins and Drivers* exception (see [NVDA 2025.1 copying.txt](https://download.nvaccess.org/releases/2025.1/documentation/copying.txt)), and each component remains under its respective license below.

---

## 64-bit Build (`TH_toonremote-1.1.3.nvda-addon`, NVDA 2026.1–2026.3)

| Component | Version / Source | License | Bundled License File |
|---|---|---|---|
| **libdatachannel** | Prebuilt 64-bit DLL ([paullouisageneau/libdatachannel](https://github.com/paullouisageneau/libdatachannel)) | MPL-2.0 | [`lib/COPYING.datachannel`](lib/COPYING.datachannel) |
| **libjuice** (statically linked in `datachannel.dll`) | [paullouisageneau/libjuice](https://github.com/paullouisageneau/libjuice) | MPL-2.0 | [`lib/COPYING.libjuice`](lib/COPYING.libjuice) |
| **usrsctp** (statically linked in `datachannel.dll`) | [sctplab/usrsctp](https://github.com/sctplab/usrsctp) | BSD 3-Clause | [`lib/COPYING.usrsctp`](lib/COPYING.usrsctp) |
| **plog** (statically linked in `datachannel.dll`) | [SergiusTheBest/plog](https://github.com/SergiusTheBest/plog) | MIT License | [`lib/COPYING.plog`](lib/COPYING.plog) |
| **OpenSSL** (statically linked in `datachannel.dll`) | `3.6.5` ([openssl/openssl](https://github.com/openssl/openssl)) | Apache-2.0 | [`lib/COPYING.openssl`](lib/COPYING.openssl) |
| **Opus (libopus)** | `1.5.2` ([v1.5.2](https://github.com/xiph/opus/releases/tag/v1.5.2)) | BSD 3-Clause (+ royalty-free patent grant) | [`lib/COPYING.opus`](lib/COPYING.opus) |

---

## 32-bit Build (`TH_toonremote-1.1.3.1-nvda2024.nvda-addon`, NVDA 2024.1–2025.3)

Built from exact upstream commits/tags for 32-bit Windows (`x86-windows-gnu`):

| Component | Version / Commit | License | Bundled License File |
|---|---|---|---|
| **libdatachannel** | `0.25.0`, commit [`d4c176b25052`](https://github.com/paullouisageneau/libdatachannel/tree/d4c176b25052) | MPL-2.0 | [`lib/x86/COPYING.datachannel`](lib/x86/COPYING.datachannel) |
| **libjuice** | `1.7.6`, commit [`9924b454794e`](https://github.com/paullouisageneau/libjuice/tree/9924b454794e) | MPL-2.0 | [`lib/COPYING.libjuice`](lib/COPYING.libjuice) |
| **usrsctp** | commit [`b80710d09ae9`](https://github.com/sctplab/usrsctp/tree/b80710d09ae9) | BSD 3-Clause | [`lib/COPYING.usrsctp`](lib/COPYING.usrsctp) |
| **plog** | `1.1.10`, commit [`94899e0b926a`](https://github.com/SergiusTheBest/plog/tree/94899e0b926a) | MIT License (© 2022 Sergey Podobry) | [`lib/COPYING.plog`](lib/COPYING.plog) |
| **Mbed TLS** | `3.6.4`, tag [`v3.6.4`](https://github.com/Mbed-TLS/mbedtls/releases/tag/v3.6.4) | Dual Apache-2.0 OR GPL-2.0-or-later (used under **GPL-2.0-or-later**) | [`lib/x86/COPYING.mbedtls`](lib/x86/COPYING.mbedtls) |
| **Opus (libopus)** | commit [`4e56a2e24403`](https://github.com/xiph/opus/tree/4e56a2e24403) | BSD 3-Clause (+ royalty-free patent grant) | [`lib/x86/COPYING.opus`](lib/x86/COPYING.opus) |
