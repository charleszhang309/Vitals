# Local host pairing

A source hub prints a one-time loopback link at startup. Open the link in the browser that will administer the hub. Pair each localhost port separately. The dashboard stores a proof in that origin’s local storage and the hub sets an HttpOnly cookie named for its listening port. A browser can send loopback cookies to another port. Privileged requests require both the cookie and the proof. Restarting the hub expires both.

The running hub publishes its current secret under the signed-in OS account’s application data directory. External desktop pairing uses the port selected by the supervisor and verifies the running listener through a socket-bound challenge. This works with a source checkout, a custom `--data-dir`, and a desktop home override.

| System | Pairing file |
| --- | --- |
| Windows | `%LOCALAPPDATA%\org.vitals.desktop\host-pairing\<port>\host.secret` |
| macOS | `~/Library/Application Support/org.vitals.desktop/host-pairing/<port>/host.secret` |

The hub also publishes `host.secret` in its data directory when that storage supports a private file. Windows requires persistent ACLs for each destination. On FAT or exFAT the hub logs the skipped destination before writing any secret bytes. A protected per-user destination still supports External desktop pairing. If neither destination is available, the source hub’s one-time browser link and the managed desktop’s in-memory handshake remain available. Use a local ACL-capable volume for the Windows account’s application data to restore automatic External pairing.
