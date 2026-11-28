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

The native menu toggle works independently of the Hub. The two IPC commands are limited to the bundled `desktop-settings` WebView at `/settings.html`. Neither a network page loaded by the desktop shell nor a browser can call them. In remote-client mode, use the native menu or bundled settings window.

- `keyboard_control_status()` returns `{enabled, post_event}`.
- `set_keyboard_control({enabled: boolean})` writes the Mac-local preference atomically and returns fresh status. It never requests or grants OS permission.
- Heartbeats report `permissions.keyboard_control_enabled` and `permissions.post_event`. Missing values from older agents mean unknown. Only an upgraded Mac Agent enforces this local kill switch. The last heartbeat can lag a toggle; the execution-side check reads the live value.
- Local audit entries record dispatch attempts, including attempts rejected by the OS after preflight. They contain a UTC timestamp, a hub origin fingerprint and device ID, and one of preset, normalized hotkey, or Unicode text length. They are not proof the foreground app acted on a key.

See the [macOS keyboard control warning](../README.md#macos-keyboard-control-advanced-opt-in) before enabling this feature.
