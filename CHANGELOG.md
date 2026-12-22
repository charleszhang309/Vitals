# Changelog

## 3.6.0-beta.4 (pre-release)

- Preview changes from a Codex task started in Vitals or view changes across its whole project. Both views are read-only and available only on allowed devices.
- Files that may contain secrets show their names only, with no diff content.
- Added the AI Tasks Deck key.
- Bundled the official Music Plus and VS Code / Cursor plugins at version 1.0.1. Shortcuts go only to the matching app, and failed plugin actions stop a macro.
- Layouts containing the AI Tasks key cannot be imported into older Vitals versions.

## 3.6.0-beta.3 (pre-release)

- Start Codex tasks on your Windows host from allowed devices.
- Review the full command or diff before approving or declining. Answer questions or interrupt a running task.
- Remote tasks are off by default. Choose allowed devices and project folders on the host.
- Optional phone notifications for AI tasks are off by default and include only task state, project name and device name.
- Approval is limited to Codex tasks started in Vitals. Codex Desktop, Codex CLI and Claude Code tasks remain status-only.

## 3.6.0-beta.2 (pre-release)

- Redesigned the AI Tasks card with a compact list, highlighting tasks that need your attention and showing live elapsed times. The wide layout includes per-device collection status.
- Added a detail sheet with device filter chips, a 12-hour timeline, and groups for tasks that need you, running tasks, and recently ended tasks.
- Moved task collection settings to Settings → AI Assistant, with a device list and per-device Claude Code hook controls.
- The AI Tasks card appears automatically on every device when collection is enabled. Hide it on individual devices in Edit layout.

## 3.6.0-beta.1 (pre-release)

- Open Quick jump from the header or with Ctrl+K (⌘K on Mac). Use the arrow keys and Enter to open a matching page, visible card, or one of the indexed settings destinations.
- Overview shows the date, selected machine, recent CPU and memory activity, GPU load or battery where available, and transfer rates. A single reading uses a meter. Offline remote devices show their last-known readings with an offline label.
- Edit layout directly from Overview. New layouts give Weather and Calendar two columns each. Existing layouts keep their widths, order and visibility.
- Control keeps the selected machine visible even with only one device.
- Filter Scratchpad by pinned items, text or files while searching. Unsaved text stays in memory when you switch pages. Closing or reloading the dashboard discards the draft.
- An AI usage response without a source list now leaves the rest of Overview available.
- Added an opt-in AI Tasks card with live Codex and Claude Code status per device, a filterable task list, configurable retention, and optional Claude Code approval hooks.

## 3.3.0 (pre-release)

Backend-first release for native app selection, peripheral batteries, display controls, per-app audio and Deck live tiles. The Hub reports device capabilities so clients can offer actions that the target supports. Existing Deck profiles continue to accept the legacy Screen Peek and screenshot presets.

### macOS: re-grant after update

Quit Vitals after updating an ad-hoc build. Remove the old Vitals app from **Screen & System Audio Recording** (录屏与系统录音), then add the updated app. If you use Deck keyboard control, repeat this for **System & App Protection Override**. Relaunch Vitals and check both grants. Local builders can sign both the app and its sidecar with their own persistent signing identity.

## 3.2.2

Mac-local keyboard consent and redacted dispatch auditing. The Hub now validates its own MagicDNS name and rate-limits Deck runs and agent queues.

Ad-hoc macOS builds need fresh Screen Recording and keyboard grants after each update. If an old grant still appears enabled, quit Vitals from the menu bar and reset the affected permission in Terminal:

- **Screen Recording** — run `tccutil reset ScreenCapture org.vitals.desktop`. Reopen the installed Vitals app, choose **Open Screen Recording Settings**, and enable Vitals under **Screen & System Audio Recording**. Quit and relaunch Vitals, check for **Allowed**, then try Screen Peek from the Hub.
- **Keyboard control** — run `tccutil reset PostEvent org.vitals.desktop`. Reopen the installed Vitals app. If you choose to enable keyboard control, review the warning below, grant Vitals access again under **Privacy & Security → System & App Protection Override**, and enable **Deck Keyboard Control** on that Mac. Quit and relaunch Vitals before testing a shortcut.

### macOS keyboard control (advanced, opt-in)

Deck keyboard control starts **off** on each Mac. The bundled settings window requires local consent to enable it, and the tray can turn it off directly. The standalone agent has a local consent command. The switch controls Deck shortcuts, presets and text snippets. Opening URLs, keeping the Mac awake and copying to the clipboard work independently.

When a Mac runs as the Hub, Deck hotkeys, desktop presets and text snippets targeting that Mac require both the local keyboard switch and the macOS grant. This also applies to DaVinci Resolve plugin actions that send keys on the Mac Hub.

**Understand the grant before enabling it.** A full macOS 27.3 *System & App Protection Override* grant allows an app to read, change, delete and export all data, including data in other accounts, browse websites as you, monitor keystrokes and windows (including background windows), and control Mac settings and apps. Vitals executes keystrokes sent from the Hub. A compromised device with access to the Hub could drive the Mac as you. [Apple’s explanation](https://support.apple.com/en-us/149699)

Enable this only on trusted networks. Use **Tailscale Serve**, never Funnel. Restrict tailnet ACLs or grants to your own devices. Never share the Hub node or pairing token. For Serve-only deployments, bind the Hub to loopback to close direct network access. [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

To revoke, turn off **Deck Keyboard Control** on that Mac first. Then remove Vitals in **System Settings → Privacy & Security → System & App Protection Override**, or run `tccutil reset PostEvent org.vitals.desktop`. Ad-hoc builds must be granted access again after every update. Keyboard dispatches are recorded in `~/Library/Logs/vitals-input.log` (1 MiB, one rotated copy). Text snippets are represented only by their length.

## 3.2.1

Fix blank-screen crashes after updates and on component errors; smooth tab switching.
