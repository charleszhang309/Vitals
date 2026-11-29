# Vitals 3.3 backend handoff

The shared contract starts at `d30ec16ee907f165f08b20e22899952e0e3a3e97`. The Windows measurements below used an in-process HTTP client, the normal Hub routes, an isolated data directory and real host hardware. The production Hub continued to run v3.2.2 throughout. Device names and audio process names are redacted.

## Windows HTTP receipts

| Call | Status | Observed response |
|---|---:|---|
| GET /api/system/info | 200 | `{"platform":"windows","name":"<Windows Hub>","capabilities":["app_audio","app_launch","appearance_toggle","apps","open_folder","peripherals","window_topmost"],"dnd":null,"appearance":"dark"}` |
| GET /api/apps?target=hub | 200 | 358 entries, sorted by name. One entry was `{"id":"ef88144d76691d567c8f0c40","name":"画图","running":false}`. The envelope included `"refreshed_at":"2026-11-29T01:37:58.493159Z"`. |
| GET /api/apps/icon?target=hub&id=ef88144d76691d567c8f0c40 | 200 | 28,187 bytes of PNG, 256×256, `Cache-Control: private, max-age=86400`. |
| GET /api/peripherals?target=hub | 200 | Three Bluetooth battery readings of 80%, 100% and 80%. Example row: `{"id":"<id>","name":"<controller>","kind":"controller","battery":100,"charging":null,"parts":null,"source":"bluetooth","updated_at":"2026-11-29T01:37:58.501089Z"}`. Envelope timestamp: `2026-11-29T01:37:58.602366Z`. |
| GET /api/display/brightness?target=hub | 200 | `{"displays":[]}` |
| POST /api/display/brightness?target=hub | 409 | `{"detail":"找不到可调节的显示器"}` for a nonexistent monitor. No monitor on this host reported writable brightness. |
| GET /api/audio/apps?target=hub | 200 | `{"sessions":[{"app":"<app>.exe","name":"<app>","percent":100,"muted":false,"active":true}]}` |
| POST /api/audio/apps/{app} | 200 | Sent the session's already observed mute state. Response: `{"app":"<app>.exe","name":"<app>","percent":100,"muted":false,"active":true}`. |
| POST /api/agents/{device_id}/apps/{cmd_id} | 503 | `{"detail":"尚未配置 Agent token"}` on the isolated Hub. A bearer-authenticated upload for a delivered apps_sync command returns 204 in the transport test. |

## macOS hardware receipts

Codex Mac captured these samples on macOS 27.3 at `121484b`. The Agent used a temporary test Hub. The macOS Hub was checked separately. Both tests left the production Hub on v3.2.2.

```json
{
  "capabilities": ["screenshot", "deck_keyboard", "open_url", "keep_awake", "clipboard_set", "open_folder", "apps", "app_launch", "brightness", "appearance_toggle", "peripherals"],
  "permissions": {"keyboard_control_enabled": true, "post_event": true, "screen_recording": true},
  "appearance": "dark",
  "dnd": false,
  "peripherals": []
}
```

| Check | Observed result |
|---|---|
| Mac Hub `GET /api/system/info` | HTTP 200. Permissions, appearance and DND matched the Agent sample. |
| `GET /api/apps` and app icon | HTTP 200, 126 apps in 1,717 ms. An icon response was a 256×256 PNG, 34,924 bytes. |
| Internal display brightness | Set 97% → 95%, confirmed the readback, then restored 97%. External DDC was untested on this setup. |
| Screen Peek | HTTP 200, 2560×1655 WebP, 285,368 bytes, 955 ms. |

The Mac could read `ioreg` and `system_profiler`. No battery-reporting peripheral was connected, and the AirPods and Magic accessory parsers were checked using fixtures. No Focus shortcut was configured, so the Agent omitted `dnd_toggle`. Real hardware verified appearance reads. Appearance changes and Automation denial were covered by mocked tests. In the desktop IPC response from `keyboard_control_status`, `regrant_hint` is a boolean. The first transition to **Vitals Local Signing** may require re-granting permissions. See the [macOS signing instructions](../README.md#macos-re-grant-access-when-the-signing-identity-changes).

## Integration notes

- New Deck actions are `app`, `brightness`, `appearance`, `dnd`, `app_volume`, `app_mute`, `window_topmost` and `open_folder`. The catalog contains the parameter schemas and folder IDs/names. Configured folder paths stay on the host.
- `region_screenshot` has Windows and macOS bindings. Existing layouts can still execute the older screenshot actions. The Control page can still take a Screen Peek.
- `/api/apps` caches for ten minutes. Use `refresh=1` for an explicit rescan. An app icon uses `app:<id>` and resolves against the tile profile's selected target. Peripheral sampling runs every minute. The capability probe refreshes every ten minutes.
- Desktop `app_info` uses the active dashboard's preferences permission. It returns `version`, `platform` and `desktop: true` for the local shell.
- Windows does not advertise DND. Its public Focus API cannot reliably read or set system-wide Do Not Disturb. The experimental WNF path has no verified reversible implementation. [Microsoft Focus documentation](https://learn.microsoft.com/en-us/windows/apps/windows-app-sdk/applifecycle/focus-session)
- Claude Code 2.1.332 supplies quota windows through its status line. The integration is opt-in. The `claude` source and public quota shape remain unchanged. Successful reads are cached for 10 minutes and unavailable data for 24 hours. [Setup](CLAUDE_QUOTA.md) · [Anthropic credential rules](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)
- The Windows comparison used one 4K capture (71 ms) and three encodes per configuration. Old: 1440×810, 93,154 bytes, 180 ms median. New: 2560×1440, 302,792 bytes, 663 ms. The newer output trades encoding time and bytes for resolution. No screenshot was retained.
- Deck startup issued one initial layout GET, previously two. Over 60 simulated playback frames the AMLL wrapper's React renders fell from 60 to zero. Tab switching stayed at one commit per switch. The screenshot toolbar no longer inherits full-width action-button styling; its icon-button regression fixture measured 38 px. Physical iPad visual verification is outstanding.

## Chinese strings for Claude Windows

| Area | Strings |
|---|---|
| Deck and editor labels | 启动应用 · 屏幕亮度 · 深浅色切换 · 勿扰模式 · 分应用音量 · 分应用静音 · 窗口置顶 · 打开常用文件夹 · 截图 · 应用 · 显示器 · 步进 · 设置 · 亮度 · 切换 · 浅色 · 深色 · 开启 · 关闭 · 文件夹 · 内置显示器 {n} |
| Inventory | 应用列表包含重复或无效的标识 · 应用列表或图标格式无效 · 该设备不支持应用列表 · 该设备不支持外设电量 · 该设备不支持启动应用 · 无法读取应用列表 · 远程应用列表同步失败 · 远程应用列表同步超时 · 找不到该应用 · 该应用没有图标 · 应用同步请求已失效 · 设备正在上传应用列表 · 应用列表同步繁忙，请稍后重试 · 应用列表超过大小限制 · 应用列表上传超时 |
| Controls | 该设备不支持调节屏幕亮度 · 该设备不支持切换系统外观 · 该设备不支持切换勿扰模式 · 该设备不支持打开文件夹 · 该设备不支持窗口置顶 · 该设备不支持分应用音量 · 该应用当前没有播放音频 · 显示器未接受亮度设置 · 找不到可调节的显示器 · 找不到该文件夹 · 没有可置顶的前台窗口 · 无法更改当前窗口的置顶状态 · 设备返回的显示器信息无效 |
| Validation and Agent dispatch | 自定义文件夹必须是已存在的绝对目录 · 自定义文件夹 ID 不可重复 · AI 用量来源无效 · 外设标识无效 · 亮度百分比必须为 0 到 100 · 至少设置音量或静音状态 · 设备请求已失效 · 显示器状态无效 · 设备指令结果无效 · 此设备不支持该操作 · 应用同步参数无效 · 应用标识无效 · 该设备不支持亮度控制 · 该设备不支持外观切换 · 该设备不支持勿扰模式 |

| macOS condition | Exact string |
|---|---|
| Automation denied (HTTP 409) | 请在这台 Mac 的「隐私与安全性 → 自动化」中允许 Vitals 控制 System Events。 |
| DND shortcut missing | 请在这台 Mac 配置用于切换勿扰模式的快捷指令。 |
| Brightness change unconfirmed | 无法确认屏幕亮度已设置 |
| Invalid custom folder | 自定义文件夹必须是已存在的绝对目录 |
| Invalid app list or icon | 应用列表或图标格式无效 |
