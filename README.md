<div align="center">

**English** | [简体中文](README_CN.md)

# Vitals

**Local-First Personal Status Hub, Cross-Device Controller & Wireless Studio Deck**

Unifies a customizable **Today Bento Dashboard**, real-time **Windows & macOS Hardware Monitoring & Remote Control**, an **iPad / iPhone Wireless Deck with Plugin Store**, **Apple Music-style Fullscreen Player & AMLL Lyrics**, **Cross-Device Scratchpad**, and an optional **AI Assistant** — designed with Liquid Glass aesthetics and zero cloud lock-in.

![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20iPadOS%2FiOS-0078D6?style=flat-square)
![Desktop](https://img.shields.io/badge/Desktop-Tauri%20v2-FFC131?style=flat-square&logo=tauri&logoColor=black)
![Backend](https://img.shields.io/badge/Backend-FastAPI%20%2B%20SQLite-009688?style=flat-square&logo=fastapi&logoColor=white)
![Frontend](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Vite-61DAFB?style=flat-square&logo=react&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-34C759?style=flat-square)

</div>

## macOS: Re-grant access when the signing identity changes

When you move from an ad-hoc release (macOS v3.2.2 or earlier) to the first identity-signed release, grant access once to the new Vitals. Quit Vitals and open **System Settings → Privacy & Security**. In **Screen & System Audio Recording** and **System & App Protection Override**, remove the old Vitals entry and add the current `/Applications/Vitals.app` for each feature you use. Review the keyboard-control grant below before allowing it. Open Vitals again and confirm the permissions in its desktop settings. Updates signed by the same identity can reuse these grants.

### Local builds and public release signing

To build locally with your own identity, run these commands from the repository root.

```sh
./desktop/scripts/create_signing_identity.sh
./desktop/scripts/build_macos.sh
```

The script verifies a non-exportable **Vitals Local Signing** key in the local login keychain with `codesign` as its authorized signer. macOS may ask permission to restrict key access and trust the public certificate for code signing. Grant access once when you switch to your own signer. Set `APPLE_SIGNING_IDENTITY=-` to request an ad-hoc build.

Public macOS releases should be built on the signing Mac with `APPLE_SIGNING_IDENTITY='Vitals Local Signing'`. Save and compare the public certificate's SHA-256 fingerprint across releases. Distribute the signed app and DMG. The embedded public certificate has only the common name `Vitals Local Signing`. The private key remains in the signing Mac's login keychain. Each macOS build checks the Mach-O files and frozen Python payloads for local build paths and the build account name.

Claude Code users can connect the local [quota status line](docs/CLAUDE_QUOTA.md) to show their five-hour and seven-day windows in the AI usage widget.

## AI task status

On the host, enable **AI Task Status** in **Settings → Host configuration**, then show **AI Tasks** in Overview’s **Edit layout**. The card follows the selected Overview device and shows which tasks need you or are running. Open it to filter recent Codex and Claude Code tasks by tool or device. Inferred waits and interruptions are labeled in the task list.

Vitals keeps the status snapshots in memory and retains completed or failed tasks for 12 hours by default. Task titles use a short excerpt of the first user message and project names use only the directory name. Optional Claude Code hooks report approval requests on each enabled device. Vitals backs up the existing `~/.claude/settings.json` before adding its entries and removes only its entries when you turn hooks off.

## Windows peripheral batteries

Vitals reports Bluetooth batteries only for connected devices. Phones are hidden by default. Set `peripherals_include_phones` to `true` in the Hub configuration to include connected phones. Computers and Hands-Free audio gateways stay hidden. Battery rows expire after ten minutes without a fresh observation.

`peripherals_vendor_hid` enables read-only battery queries for supported Logitech HID++ 2.0, Razer and ROG OMNI receivers. Razer support covers the Viper V4 Pro and the Mouse Dock V2 Pro with one connected Basilisk V4 Pro in the first slot and an empty second slot. The dock reports battery level with charging status unavailable. The BlackShark V2 Pro (2023) receiver is outside the query allowlist. Supported devices report under their own model name. Vitals uses shared handles and polls at most once a minute. A sleeping device or busy receiver may temporarily disappear.

If a Logitech device reports only voltage or a battery band, the percentage is shown as unavailable. ROG OMNI queries are limited to models backed by hardware reports: Azoth, Azoth X, Azoth Extreme SE, Strix Morph 96 Wireless and Keris II Ace.

## macOS keyboard control (advanced, opt-in)

Deck keyboard control starts **off** on each Mac. The bundled desktop settings require local consent to enable it, and the tray can turn it off directly. For a standalone agent, use the [local consent command](mac_agent/README.md#macos-键盘控制高级功能需主动开启). The switch controls Deck shortcuts, presets and text snippets. Opening URLs, keeping the Mac awake and copying to the clipboard work independently.

**Understand the grant before enabling it.** A full macOS 27.3 *System & App Protection Override* grant allows an app to read, change, delete and export all data, including data in other accounts, browse websites as you, monitor keystrokes and windows (including background windows), and control Mac settings and apps. Vitals executes keystrokes sent from the Hub. A compromised device with access to the Hub could drive the Mac as you. [Apple’s explanation](https://support.apple.com/en-us/149699)

Enable this only on trusted networks. Use **Tailscale Serve**, never Funnel. Restrict tailnet ACLs or grants to your own devices. Never share the Hub node or pairing token. For Serve-only deployments, bind the Hub to loopback in the source configuration and leave `local_only` false. Choosing **Local only** in Network settings also disables Serve access after restart. [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

To revoke, turn off **Deck Keyboard Control** on that Mac first. Then remove Vitals in **System Settings → Privacy & Security → System & App Protection Override**, or run `tccutil reset PostEvent org.vitals.desktop`. Keyboard dispatches are recorded in `~/Library/Logs/vitals-input.log` (1 MiB, one rotated copy). Text snippets are represented only by their length.


---

## Screenshots

| Vitals Deck (Touch Console) | Overview Dashboard (Bento Widgets) |
| :---: | :---: |
| ![Vitals Deck](docs/screenshots/deck.png) | ![Today Dashboard](docs/screenshots/today.png) |

| Cross-Device Control & Audio | Fullscreen Now Playing & Lyrics |
| :---: | :---: |
| ![Control Center](docs/screenshots/control.png) | ![Fullscreen Lyrics](docs/screenshots/lyrics.png) |

---

## Prerequisites (For iPad / iPhone / Multi-Device Access)

If you only use Vitals on a single desktop, simply install the app and open `http://127.0.0.1:3993/`.  
To **access Vitals securely from your iPad, iPhone, or remote MacBook over HTTPS** (free, private tailnet, no public IP or port forwarding required), set up **Tailscale** first:

1. **Install & Sign in to Tailscale**: Install [Tailscale](https://tailscale.com/download) on your hub computer (Windows or Mac) and your iPad / iPhone / secondary Mac using the same account.
2. **Enable MagicDNS & HTTPS**:
   - Open the [Tailscale Admin Console → DNS](https://login.tailscale.com/admin/dns);
   - Enable **MagicDNS**;
   - Scroll down and click **Enable HTTPS**.
3. **Done**: In the Vitals desktop **Setup Wizard**, click **One-Click Setup** to automatically configure `tailscale serve --bg 3993` and generate your trusted `https://<your-device>.<your-tailnet>.ts.net/` URL with a QR code for your iPad/iPhone.

---

## Quick Start

### Option 1: Desktop Installer (Recommended — No Python / Node.js Required)

1. Download the latest release from **[GitHub Releases](https://github.com/charleszhang309/Vitals/releases/latest)**:
   - **Windows (x64)**: `Vitals_x.x.x_x64-setup.exe` (recommended) or `.msi`
   - **macOS (Apple Silicon)**: `Vitals_x.x.x_aarch64.dmg` (drag `Vitals.app` to `Applications`)
   - *(Note: Open-source builds are currently locally signed without Apple/EV notarization. If prompted by OS security on first launch, choose "Run anyway" / "Open anyway".)*
2. **First-Run Setup Wizard**:
   - **Hub Mode**: Click one-click setup to auto-configure Tailscale HTTPS, detect local weather & timezone, and generate a pairing token for secondary devices.
   - **Remote Agent Mode (e.g., secondary MacBook)**: Enter your hub's HTTPS URL and pairing token to sync hub data and run a lightweight outbound control agent.
3. **Tray / Menu Bar & Native Chrome**: Closing the main window releases WebView memory and minimizes Vitals cleanly to the Windows tray or macOS menu bar (macOS supports **Hide Dock Icon** and **Launch at Login** toggles).

---

### Option 2: Run from Source & Manual `config.json`

<details>
<summary>Expand source deployment and manual config.json reference</summary>

#### 1. Requirements
- **Windows 10/11** or **macOS 13+**
- **Python 3.10+**
- **Node.js 20.19+** or **22.12+**

#### 2. One-Click Dev Scripts
- **Windows**: Run `.\start_service.bat` in the repository root.
- **macOS**: Run `./start_service.sh` in the repository root.

The scripts automatically create `.venv`, install dependencies, copy `config.example.json` to `config.json`, build the frontend into `backend/static/`, and start the server on `0.0.0.0:3993`.

#### 3. Key `config.json` Fields
*(Desktop users can configure these visually under **Settings → Host Config** without editing JSON manually.)*
- `weather`: `city_name`, `latitude`, `longitude` (uses free Open-Meteo API).
- `health`: `timezone` (e.g. `America/Toronto`), optional `export_dir`, and `ingest_token`.
- `calendar.sources`: Two-way `icloud` (CalDAV + app-specific password), `google` / `outlook` (OAuth refresh token), and read-only `.ics` feeds.
- `ai`: `enabled`, `api_key`, `model`. Edit `backend/agent.md` to customize assistant persona with hot reload.
- `webhook`: `kind: "bark"`, `bark_url_template` (`https://api.day.app/<DEVICE_KEY>/{title}/{body}`), `daily_briefing_time`.
- `agents.token`: Shared pairing token for remote desktop agents.
- `launchers`: Whitelisted quick launchers (`[{"id": "steam", "name": "Steam", "kind": "app", "target": "..."}]`).
- `fancontrol_exe` and `power_modes.<mode>.fan_profile`: Use absolute paths to existing local `.exe` and `.json` files. Use the files' actual locations on a local drive. Network shares, device paths, `..` components, symlinks, and junctions are rejected.

#### 4. Manual Tailscale Serve HTTPS
```bash
tailscale serve --bg 3993
tailscale serve status
```

Open the full HTTPS address printed by Serve, such as `https://<host>.<tailnet>.ts.net/`. Tailscale issues its TLS certificate for the full name. The short MagicDNS name works with plain HTTP, for example `http://<host>:3993/` when the Hub listens on the tailnet interface. [Tailscale HTTPS certificates](https://tailscale.com/docs/how-to/set-up-https-certificates)

</details>

---

## Core Features

### 1. Vitals Deck (Studio Glass + Plugin Store)
Click the grid icon in the top bar (especially great in fullscreen on an iPad next to your monitor):
- **Glass Keys & Custom Covers**. Mix standard `1×1` and wide `2×1` keys. Pick a vector icon or upload a PNG, JPG, WebP, or SVG cover that syncs across devices.
- **Touch Strip**. Adjust speaker and microphone volume, mute either channel, and play, pause, or skip on the selected host. Swipe the board to change scenes.
- **Four Key Types**: Trigger Actions, Two-State Toggles, Live Data Tiles (CPU/GPU temp, Focus countdown, AI Quota, AI Tasks), and Scenes / Nested Folders (`3×2` to `6×3` grids, drag-and-drop editing, JSON import/export).
- **AI Tasks** shows Codex and Claude Code activity on a separate 1×1 key. Tap to see the task list. If exactly one task needs your input and it’s a managed Codex task you can access, the key opens that task directly. Tapping the key never approves a request.
- **Temporary Target Switching**: Control Windows or your remote MacBook directly from Deck; exits cleanly back to your default host when leaving Deck.
- **Built-in Universal Engine**:
  - Cross-platform **Hotkeys & Text Snippets** (Windows `SendInput`, macOS `CGEvent` with the local Deck keyboard opt-in and PostEvent grant).
  - **OS Desktop Presets**: Switch virtual desktops, snap windows, `Win+Tab` / Mission Control / `Cmd+Tab`.
  - **Multi-Action Macros** (up to 8 steps with configurable millisecond delays), **HTTP Webhooks** (configured on the hub in `config.json`), and native Vitals actions.
- **In-App Plugin Store & Open Plugin SDK (`plugins/`)**:
  - Install official or GitHub ZIP plugins, enable or disable them, and save settings such as the OBS connection from a paired host session on the hub computer.
  - Ships with official cross-platform plugins for **OBS Studio** (9 actions and live feedback), **DaVinci Resolve** (14 editing actions), **VS Code / Cursor** (10 editor actions), and **Music Plus** (6 media actions and live track metadata). Browse the [official plugin catalog](plugins/README.md#官方插件--official-plugins).
  - Build your own plugins with our lightweight declarative contract in [Deck Plugin SDK](plugins/README.md).

### 2. Cross-Platform Control & 3-Tier Smart Sampling
- **Seamless Hub & Remote Switching**: Switch between Windows and MacBook in one click; offline agents hide automatically in Control view.
- **Hardware Telemetry & Smart Sampling**:
  - Windows uses LibreHardwareMonitor + `psutil` fallback (per-core loads, top 5 memory processes, usage/temperature charts); macOS reads native battery health/cycles and primary disk.
  - **Sampling Modes** (`Settings → System Status`):
    - **Smart** *(default)*: **1s** while a visible client is actively viewing Monitor/Control/Deck (auto-wakes immediately on interaction), **5s** while viewing Today/Scratchpad or in background, **15s** when all UI windows are closed (tray idle).
    - **Live**: Fixed **1s** interval.
    - **Eco**: Fixed **5s** interval.
- **Quick Controls & Screen Peek**: Power modes, Lock, Display Off, Sleep, Keep Awake (`caffeinate`), Scheduled Shutdown, Whitelisted Quick Launchers, and on-demand **Screen Peek** live screenshots.
- **Dual-Layer Audio & AMLL Fullscreen Lyrics**: Switch both speaker output and microphone input devices, mute/adjust levels independently, control media playback across players, and enjoy Apple Music-style fullscreen lyrics powered by `@applemusic-like-lyrics/react`.

### 3. Today Dashboard, Utilities & Bilingual UI
- **Quick jump** opens from the magnifying glass or **Ctrl+K** (**⌘K** on Mac) outside text fields. Search for a page, a visible Overview card, or one of four settings destinations (Edit layout, Appearance settings, Wallpaper, and System status). Use ↑ and ↓ to choose, Enter to open and Escape to dismiss.
- **Overview** shows the most recent readings from your selected device. Select the Hub or an online remote device’s readings to open hardware monitoring. Offline remote devices show labeled last-known readings without a monitor link. Hub sparklines show the latest contiguous sequence of samples. Choose **Edit layout** beside the date to arrange the cards in a dialog sized within the device’s safe area. On new layouts, Weather and Calendar start wide.
- **Scratchpad** combines search with All, Pinned, Text and Files filters. Switching tabs keeps your draft in memory until you reload or close Vitals.
- **Customizable Bento Grid**: Toggle cards, reorder, and switch between `1×1` and `2×1` wide split layouts (**English & Simplified Chinese** instant switching, auto-matches system locale).
- **Widgets**:
  - **Weather** (Open-Meteo, AQI, hourly & 7-day forecast with automatic city geocoding & timezone).
  - **Health Rings & Trends** (compatible with iPhone *Health Auto Export v2* and Android *HCGateway / Health Sync / Tasker*).
  - **Two-Way Calendar** (iCloud CalDAV, Google Calendar, Outlook, `.ics` feeds).
  - **AI Usage Quota & Heatmap** (auto-parses local **Codex CLI** 5h/7d quotas and **Claude Code** 12-week token heatmaps).
  - **Tasks & Micro-Habits**, **Countdowns**, **Currency Converter** (`24H / 7D / 30D / 1Y` charts), **Fullscreen Focus Clock**, **Cross-Device Scratchpad** (file/image/text transfer + client-side PDF/DOCX/XLSX/CSV preview + pinning & search), and **Optional Expenses & Subscriptions** (custom base currency, monthly budget bar, and iPhone Apple Pay Shortcuts ingest).

---

## Mobile Integration (iPhone / Android)

<details>
<summary>1. iPad / iPhone PWA & Apple Pay Auto-Expense Shortcut</summary>

- **Install PWA**: Open `https://<your-device>.<your-tailnet>.ts.net/` in Safari on iPad/iPhone → Share → **Add to Home Screen** for fullscreen native-like Deck & Dashboard access.
- **Apple Pay Auto-Expense (iOS 17+ Shortcuts Automation)**:
  1. Open **Shortcuts → Automation → `+` → Transaction** (set to Run Immediately).
  2. Add **Get Contents of URL**:
     - URL: `https://<your-device>.<your-tailnet>.ts.net/api/expenses/ingest`
     - Method: `POST`, Body: `JSON` (`amount`, `merchant`, `card`).

</details>

<details>
<summary>2. Health Sync (Apple Health & Android Health Connect)</summary>

- **iPhone (Health Auto Export)**: Configure a **REST API** automation (`JSON / Version 2`) pointing to `https://<your-device>.<your-tailnet>.ts.net/api/health/ingest`.
- **Android**: Push JSON via **HCGateway** or **Tasker + Health Connect** to `/api/health/ingest`, or sync files via **Health Sync** to `health.export_dir`.

</details>

---

## Credits

- [Tauri](https://v2.tauri.app/) — Lightweight cross-platform desktop framework
- [Bitfocus Companion](https://github.com/bitfocus/companion) & [Macro Deck](https://github.com/Macro-Deck-App/Macro-Deck) — Architectural inspiration for the Action / Feedback / Variable plugin contract
- [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) — Windows hardware sensors
- [AMLL (applemusic-like-lyrics)](https://github.com/amll-dev/applemusic-like-lyrics) — Apple Music-style synced lyrics rendering
- [LRCLIB](https://lrclib.net/) & [Open-Meteo](https://open-meteo.com/) — Free open lyrics, weather, air quality, and geocoding APIs
- [TaskBarWidget](https://github.com/NoctisWang528/TaskBarWidget) — Multi-source lyrics matching and AI usage heatmap design reference
- [FastAPI](https://fastapi.tiangolo.com/), [React](https://react.dev/), [Vite](https://vite.dev/), [ECharts](https://echarts.apache.org/), [Framer Motion](https://www.framer.com/motion/), [Lucide](https://lucide.dev/), [PyWinRT](https://github.com/pywinrt/pywinrt), [pycaw](https://github.com/AndreMiras/pycaw)

---

## License

Released under the [MIT License](LICENSE).
