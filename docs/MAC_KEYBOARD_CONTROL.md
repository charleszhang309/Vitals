# v3.2.2 keyboard control and Hub access review

## Where commands are trusted

| Surface | Access boundary |
| --- | --- |
| Network listener | The default is IPv4 wildcard port 3993. Desktop mode also opens missing loopback listeners. A wildcard bind does not make every connected peer eligible. The middleware admits loopback and Tailscale IPv4/IPv6 peers. Serve proxies appear as loopback. |
| Web dashboard and API | Authorized network peers can use the dashboard without an application login. This includes data reads, backup export/restore, AI, media, control, Deck layout and execution, and web agent controls. Tailscale device ACLs are part of the authorization boundary. The Hub cannot distinguish authorized end users behind Serve. |
| Deck and device commands | `POST /api/deck/run` resolves a saved layout revision, target and slot. Direct `POST /api/agents/{device_id}/command` accepts a restricted command union that excludes keyboard input. The Hub checks Mac capability and reported permission before enqueue. The Mac independently checks its local preference and its own PostEvent preflight before dispatch, including queued commands and Mac-as-Hub input. |
| Agent transport | Heartbeat, command SSE, results, artwork uploads, screenshot receipts and Reminders sync require the shared Agent Bearer token. The Hub compares bytes with `compare_digest`. The shared token authenticates the Agent group, not a specific device ID. Rotate it and restart the Hub (including established streams) if any paired device or token is compromised. |
| Narrower interfaces | Setup requires direct loopback, a loopback Host and no forwarding/proxy headers. Plugin management requires local authorization or the separate Deck management key. Health ingest also requires its token when configured. |
| Credential storage | The Hub pairing token and Mac pairing config are local secrets on disk. Desktop settings use owner-only temporary files on Unix or inherited user-profile ACLs on Windows. The standalone Mac installer sets its config to mode 0600. These files are not encrypted by Vitals. |
| Browser checks | Require a unique Host. Accept the machine's hostname, its own MagicDNS name or short name obtained from local Tailscale, localhost and eligible IP literals. Browser HTTP API and WebSocket origins must match scheme, host and effective port. HTTPS termination is recognized for loopback proxies. Duplicate origins and cross-site fetches are denied. No permissive CORS middleware is installed. Non-browser clients without Origin still rely on the network boundary. |
| Rate limits | 30 Deck runs per rolling second across the Hub, and 40 enqueued commands per rolling second per device across producers. Excess returns 429 and Retry-After. The separate per-target execution lock, eight-step macro bound and 32-entry queue cap remain in effect. Limits do not authenticate a caller. |

## Contract for the macOS settings UI

The native menu works independently of the Hub. When keyboard control is off, its menu item opens the consent section of desktop settings. When it is on, the item turns it off. All four IPC commands are limited to the bundled `desktop-settings` WebView at `/settings.html`. Network pages and browsers have no access to these commands.

- `keyboard_control_status()` returns `{enabled, post_event}` from the bundled sidecar.
- `set_keyboard_control({enabled: boolean})` writes the Mac-local preference atomically and returns the sidecar's status. It never requests or grants OS permission.
- `screen_capture_status()` returns `{allowed}` from the sidecar's screen recording preflight.
- `request_screen_capture()` returns `{allowed}`. It requests screen recording access from the sidecar after a user action and opens System Settings if access is still unavailable.
- Heartbeats report `permissions.keyboard_control_enabled`, `permissions.post_event`, and `permissions.screen_recording`. Missing values from older agents mean unknown. Only an upgraded Mac Agent enforces this local switch. The execution-side check reads the live value, including before each text chunk.
- Local audit entries record dispatch attempts, including attempts rejected by the OS after preflight. They contain a UTC timestamp, a hub origin fingerprint and device ID, and one of preset, normalized hotkey, or Unicode text length. They are not proof the foreground app acted on a key.

On macOS 27.3, Simplified Chinese System Settings uses **隐私与安全性 → 录屏与系统录音** for Screen & System Audio Recording, and displays **System & App Protection Override** in English.

See the [macOS keyboard control warning](../README.md#macos-keyboard-control-advanced-opt-in) before enabling this feature. For a standalone LaunchAgent, see [the Mac agent instructions](../mac_agent/README.md#macos-键盘控制高级功能需主动开启).

## Deck preset shortcuts

The picker lists these platform defaults. On macOS, Mission Control, Show Desktop, Spotlight and both desktop navigation presets use the current System Settings binding when one is configured. An explicitly disabled binding returns HTTP 409.

| Preset | Windows | macOS |
| --- | --- | --- |
| `desktop_left` | `ctrl+win+left` | `ctrl+left` |
| `desktop_right` | `ctrl+win+right` | `ctrl+right` |
| `snap_left` | `win+left` | — |
| `snap_right` | `win+right` | — |
| `new_desktop` | `ctrl+win+d` | — |
| `close_desktop` | `ctrl+win+f4` | — |
| `task_view` | `win+tab` | — |
| `mission_control` | — | `ctrl+up` |
| `switch_app` (existing layouts only) | — | `cmd+tab` |
| `task_manager` | `ctrl+shift+escape` | — |
| `snipping_tool` | `win+shift+s` | — |
| `show_desktop` | `win+d` | `f11` |
| `maximize_window` | `win+up` | — |
| `spotlight` | — | `cmd+space` |
| `screenshot_area` | — | `cmd+shift+4` |
