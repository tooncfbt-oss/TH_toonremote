# TH Toon Remote

**TH Toon Remote** is an NVDA add-on for remote computer control with two-way voice chat, remote system audio (Stereo Mix), clipboard sharing, and large file transfer.

It uses a hybrid architecture: connections start over the Cloudflare Relay (WSS port 443) and automatically upgrade to direct P2P (`libdatachannel`) across control, voice, and file channels, falling back to the relay seamlessly if needed.

Two packages are available and interoperate seamlessly across versions:
- **64-bit build:** NVDA 2026.1 or later (tested up to 2026.3)
- **32-bit build:** NVDA 2024.1 through 2025.3

## Connect and control

1. Open the NVDA menu, go to **Tools > TH Toon Remote > Connect...** (or press `Alt+NVDA+Page Up` or `Alt+NVDA+R`).
2. On the controlling computer choose **Control another computer**; on the target choose **Allow this computer to be controlled**.
3. Enter the same key on both computers and choose **OK**.

Each key can be used by only one pair of computers at a time. Standard connections enable remote control, clipboard sharing, two-way microphone, and file transfer.

Press `Windows+Shift+F11` on either computer to open the **TH Toon Remote Control Center** with all currently usable actions (press `Escape` to close). On the controlling computer, press `Windows+F11` to toggle local/remote control directly. If the connection or target computer disconnects while controlling remotely, keyboard control always returns to your local computer automatically. To use TH Toon Remote on the Windows secure desktop, copy NVDA's saved settings to secure screens from General settings on the controlled computer. Sending `Control+Alt+Delete` requires an installed copy of NVDA on the target computer.

The **Tools > TH Toon Remote** menu only shows commands that are usable in the current state, and **Mute remote / Unmute remote** appears only on the controlling computer.

## Keyboard shortcuts

- `Alt+NVDA+Page Up` or `Alt+NVDA+R`: Open Connect dialog
- `Alt+NVDA+Page Down`: Disconnect
- `Windows+F11`: Switch control between local and remote computers
- `Windows+Shift+F11`: Open TH Toon Remote Control Center (centralized list of all usable actions including switching computers, sending files, checking status, muting my mic or the other computer's mic, and controller-only remote mute; press `Escape` to close)
- `Alt+NVDA+M`: Mute or unmute my microphone
- `Alt+NVDA+U`: Mute or unmute the other computer's microphone locally
- `Alt+NVDA+Home`: Mute or unmute remote NVDA speech (controller only)
- `Alt+NVDA+End`: Send clipboard text to the other computer
- `Alt+NVDA+F`: Open Send file dialog
- `Alt+NVDA+Delete`: Send Control+Alt+Delete

Unbound scripts for **Announce connection mode (P2P / Relay)** and **Toggle remote system audio (Stereo Mix)** are also available in NVDA's Input Gestures dialog.

## Two-way voice and system audio (Stereo Mix)

### Two-way microphone
The microphone starts muted when you connect; press `Alt+NVDA+M` to unmute. Audio uses Opus 48 kHz with voice activity detection, and automatically falls back to Pure-Python G.711 u-law on Windows 11 systems where Smart App Control blocks native DLLs.

### System audio (Stereo Mix) over P2P
In **Tools > TH Toon Remote** or the **Control Center** (`Windows+Shift+F11`), the controller can toggle **Listen to system audio (Stereo Mix)** when connected via **P2P** (it is unavailable over the relay and stops automatically if P2P drops).

- **Windows 11 target:** Uses WASAPI Process Loopback excluding the NVDA process, so you hear stereo media, remote NVDA speech, and two-way microphone together without echo.
- **Windows 10 target:** Falls back to WASAPI Device Loopback and temporarily mutes remote NVDA speech on the controller to prevent double-talk, restoring your previous mute state when stopped.

## File transfer and encryption

Either computer can send files up to **5 GB** over P2P (or via relay fallback). The receiver is always asked to confirm before any data is sent. When microphone voice or system audio is active during a P2P transfer, chunks are automatically paced so audio stays smooth without stuttering. In the transfer window, press `Space` for progress and `Escape` to cancel.

Microphone audio, Stereo Mix system audio, and file contents are encrypted end-to-end with **AES-256-GCM** using separate derived keys (`PBKDF2-HMAC-SHA256`) from your connection key. The connection key itself is hashed one-way into a room name and never sent in plain text to the relay. Use a long, hard-to-guess key.

## Options, debug log, and updates

Open **Options...** in the TH Toon Remote menu to switch between Thai (default) and English, configure auto-connect, and adjust microphone, announcement, or automatic error-log preferences. Diagnostic logs are written to `%TEMP%\TH_toonremote_debug.log`; errors are sent automatically by default (temporary, with duplicate prevention), or you can use **Copy debug log** / **Send debug log to developer...** in the menu. After a successful upload to the developer, the local debug log file is deleted automatically.

TH Toon Remote checks for updates automatically via Cloudflare Workers (using separate channels for 64-bit and 32-bit NVDA), or you can click **Check for update** in Options at any time.

## License and source code

TH Toon Remote is licensed under **GNU General Public License Version 2 (GPLv2)**, adapted from NVDA 2025.1 Remote Access © 2015–2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and contributors (modifications © 2026 Toon).

**Attribution & Inspiration:** Adapted in part from the add-on architecture and inspired by the integrated two-way voice chat and file transfer workflow of **oabiRemote** ([oabi.net](https://oabi.net)) under GPLv2. TH Toon Remote is an independent project using its own Cloudflare Relay and P2P backend; it does not use oabi.net servers and is not officially affiliated with oabi.net.

Compiled DLLs in `lib/` are bundled under NVDA's *Non-GPL Components in Plugins and Drivers* exception: `libdatachannel` and `libjuice` (MPL-2.0), `usrsctp` (BSD 3-Clause), `plog` (MIT), `Opus` (BSD 3-Clause + royalty-free patent grant), `OpenSSL 3.6.5` (Apache-2.0, 64-bit), and `Mbed TLS 3.6.4` (used under GPL-2.0-or-later, 32-bit).

See `COPYING`, `THIRD_PARTY.md`, and the source repository at [github.com/tooncfbt-oss/TH_toonremote](https://github.com/tooncfbt-oss/TH_toonremote).
