# Local host pairing

A loopback listener can serve a private Tailscale Serve deployment. The Network settings “Local only” option saves `local_only: true` and disables remote access after restart. In direct-access mode the hub keeps loopback available while waiting for its selected Tailscale addresses. It retries after 5 seconds, doubling the delay up to 60 seconds, and stops retrying once all selected addresses are listening. Opening Network settings or processing a private Serve status refresh lets the hub pick up address changes. Private Serve can use the IPv4 loopback listener on either address family.

An enrolled device can rotate its bearer by sending its current bearer to its enrollment endpoint with the same role. For a lost credential or revoked ID, a host administrator can call the same endpoint from a paired direct-loopback dashboard with the host proof and shared enrollment bearer. Install the returned bearer on the replacement device. A new device ID can enroll normally.

Owner-authenticated rotation retains receipts for delivered commands, including late scene results. Queued work and pending transfers expire. Revocation and host-authorized replacement also discard the delivered-command history. A device-scoped request with a missing enrollment returns 401 with `X-Vitals-Pairing: device_not_enrolled`. A revoked device gets 403 with `device_revoked`. A stale bearer for an active ID gets 401 without a missing-enrollment marker. The enrollment limit returns 409 with a `detail` field.

Setup verifies the configured loopback upstream before displaying its Serve URL. For a `localhost` rule, every responding address family must prove the current hub identity. Network settings can turn off a configured private rule even when the upstream is unreachable or Local only is active.

On the first startup with a beta loopback configuration, the hub checks for a private Serve rule targeting the **saved port**. A matching rule preserves Serve access. A missing rule or unavailable Tailscale selects Local only. Beta used the same setting for Local only and a loopback Serve deployment. If you selected Local only and separately configured a matching rule, turn off Serve and select Local only again. With a temporary `--port` or an unwritable settings file, the hub logs and applies the decision in memory. A subsequent ordinary launch can save the migration.

A source hub prints a one-time loopback link at startup. Open the link in the browser that will administer the hub. Pair each localhost port separately. The dashboard stores a proof in that origin’s local storage and the hub sets an HttpOnly cookie named for its listening port. A browser can send loopback cookies to another port. Privileged requests require both the cookie and the proof. Restarting the hub expires both.

The running hub publishes its current secret under the signed-in OS account’s application data directory. External desktop pairing uses the port selected by the supervisor and verifies the running listener through a socket-bound challenge. This works with a source checkout, a custom `--data-dir`, and a desktop home override.

| System | Pairing file |
| --- | --- |
| Windows | `%LOCALAPPDATA%\org.vitals.desktop\host-pairing\<port>\host.secret` |
| macOS | `~/Library/Application Support/org.vitals.desktop/host-pairing/<port>/host.secret` |

The hub also publishes `host.secret` in its data directory when that storage supports a private file. macOS checks that each destination is an ownership-enforcing APFS or HFS volume and checks the empty file’s owner and permissions before writing. Windows requires persistent ACLs for each destination. On FAT or exFAT the hub logs the skipped destination before writing any secret bytes. A protected per-user destination still supports External desktop pairing. If neither destination is available, the source hub’s one-time browser link and the managed desktop’s in-memory handshake remain available. Use a local ACL-capable volume for the Windows account’s application data to restore automatic External pairing.

## Stable route audit

The audit compared 203 beta 6 method-and-path entries with 208 entries registered in the Windows hub with Setup enabled. Every baseline entry was present. The additional registrations were `POST /api/host/challenge`, `POST /api/host/backup-ticket`, `POST /api/host/restart-ticket`, `POST /api/deck/run/cancel`, and `GET /api/alerts/ambient`. The restart ticket arrived during the stable fix round.

The final shared-checkout audit found 209 method/path registrations, including all 203 beta 6 entries. In-process requests without credentials received 403 on all 45 C1 operations, 401 on all 12 agent-bearer operations, and 403 on all eight Windows media-helper operations. All 11 device-bound operations denied another enrolled agent's bearer. The hub-wide Reminders operation denied a viewer bearer. GET `/api/alerts/settings` now requires C1. Loopback HTTP proxy provenance remains a separate deployment issue.

| Prefix | Methods and paths | Required authority |
| --- | --- | --- |
| `/api/setup` | GET `/wizard`, `/config`, `/health/imports`, `/geocode`, `/tailscale`, `/deck/plugins/key` · PATCH `/config` · POST `/wizard/provision`, `/agents/token`, `/webhook/test`, `/notifications/test`, `/tailscale/serve` | Direct loopback, port-specific cookie and origin proof (C1) |
| `/api/setup` | GET `/status` | Direct loopback bootstrap. Native External attachment also requires a verified hub handshake before dashboard navigation. |
| `/api/host` | POST `/challenge`, `/code`, `/session` | Direct loopback. The code issuer requires mutual proof on the original socket. Redemption requires an unused code. |
| `/api/host` | POST `/backup-ticket`, `/restart-ticket` | C1. Download grants are single-use. Restart tickets are signed and short-lived. |
| `/api/system/backup` | GET base · POST `/inspect`, `/restore`, `/restore/{token}` · DELETE `/inspect/{token}` | C1. GET also accepts the corresponding cookie and one-use download grant over direct loopback. |
| `/api/system` | GET, PUT `/sampling` | C1 |
| `/api/control` | GET `/power/plans` · GET, PUT `/power/slots`, `/power/modes` · POST `/webhook/test` | C1 |
| `/api/control` | POST `/power` | Configured presets use private network admission. The shared mutation requires C1 for an unconfigured overlay change through Control, Deck or AI. |
| `/api/ai` | PATCH `/settings` · GET, PUT, DELETE `/instructions` | C1 |
| `/api` | GET, PATCH `/alerts/settings`, `/alerts/task`, `/rates/settings`, `/scratchpad/settings` | C1. GET `/alerts/ambient` and historical alert context expose dashboard data. |
| `/api/deck` | POST `/plugins/install`, `/plugins/{plugin_id}/toggle` · PUT `/plugins/{plugin_id}/config` · DELETE `/plugins/{plugin_id}` | C1. GET `/plugins` redacts management data for unpaired clients. |
| `/api/deck` | POST `/run/cancel` | Initiating client and run generation |
| `/api/deck` | GET `/launchers/{launcher_id}/open` | Dashboard access. The selected tile, layout revision, and scene generation must match. The destination must be a configured URL launcher. |
| `/api/agents/{device_id}` | DELETE base and `/token` | C1 |
| `/api/agents/{device_id}` | POST `/enroll`, `/receipt-code` | New enrollment uses the shared pairing bearer. Replacement requires the current credential and same role, or host authorization. Revoked identities require host authorization. Receipt codes require an active matching agent or viewer. |
| `/api/agents/{device_id}` | POST `/heartbeat`, `/artwork`, `/apps/{cmd_id}`, `/commands/{cmd_id}/result`, `/commands/{cmd_id}/screenshot`, `/commands/{cmd_id}/screenshot/start`, `/commands/{cmd_id}/screenshot/error/{code}` · GET `/commands/stream`, `/commands/{cmd_id}/clipboard-image` | Matching agent bearer (C2), or a recorded pre-upgrade identity using the shared credential. Viewer and revoked identities cannot operate. Command uploads also verify delivery. |
| `/api/scratchpad` | POST `/device-session`, `/{id}/deliveries`, `/{id}/deliveries/open` · GET base · DELETE `/deliveries/{id}` | One-use device code for session creation. Acknowledgment/open requires the active recipient identity and cancellation requires the sender. Anonymous sending remains available. Claiming the hub requires C1. |
| `/api` | POST `/todos/sync/reminders`, `/health/ingest` | Hub-wide Reminders sync accepts an agent or legacy shared bearer. Health ingestion checks its configured ingest bearer when enabled. |
| Windows media helper | GET `/state`, `/artwork` · POST `/action`, `/scene/media` · GET, POST `/volume`, `/scene/audio` | Separate loopback application with a private bearer on all eight operations |

The other routes retain dashboard network admission, including the shared focus timer (C3), agent artwork reads, aliases and command enqueue.
