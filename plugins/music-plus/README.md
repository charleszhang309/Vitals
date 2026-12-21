# Music Plus / 音乐增强

在 Deck 插件商店安装并启用 **Music Plus**。将 `default_player` 设为 `auto`、`spotify` 或 `apple-music`，并可填写 `playlist_uri`。按键可通过 `uri` 覆盖默认链接。支持 `https:`、`http:`、`spotify:` 和 `music:`，由主中心的系统链接处理程序打开。

Install **Music Plus** from the Deck Plugin Store. Choose Auto, Spotify or Apple Music and optionally set a default playlist link. A button's `uri` can override it. The Hub opens validated web, Spotify and Music links using the OS link handler.

| Action / 动作 | Windows | macOS |
| --- | --- | --- |
| ⏯ Play/pause / 播放暂停 | OS media session | Music / Spotify, system media keys in Auto |
| ⏭ Next / 下一首 | OS media session | Same / 同上 |
| ⏮ Previous / 上一首 | OS media session | Same / 同上 |
| ♥ Like / 收藏 | Foreground Spotify toggle | Music favorite, foreground Spotify toggle |
| 🔀 Shuffle / 随机播放 | Supported OS sessions, Spotify shortcut fallback | Music / Spotify |
| 📂 Open playlist / 打开歌单 | System link handler | System link handler |

Spotify 的收藏快捷键会切换喜欢状态，需要 Spotify 桌面应用处于前台。macOS 的 Music/Spotify 需要自动化权限，媒体键和 Spotify 快捷键需要启用 Vitals Deck 键盘控制。其他 macOS 播放器可通过系统媒体键控制，曲目信息取决于系统及播放器支持情况。

Spotify's Like shortcut toggles the saved state and requires the foreground desktop app. macOS Music and Spotify use Automation permission. System media keys and Spotify shortcuts require Deck keyboard control. Other macOS players can accept system media keys in Auto mode. Their metadata is unavailable unless exposed by the supported Music/Spotify interfaces. Windows metadata comes from supported OS media sessions.

可将 `is-playing` 用作按键状态，或将 `track`、`artist`、`player` 用作显示变量。状态按需后台刷新（播放时约 5 秒，暂停或空闲时约 15 秒），首次读取可能为空，无人读取时停止刷新。

Add `is-playing` as feedback or display `track`, `artist`, or `player`. On-demand background refreshes are cached for about 5 seconds while playing and 15 seconds otherwise. Initial values may be empty. No refresh loop runs when the Deck stops reading. See [Spotify shortcuts](https://support.spotify.com/us/article/keyboard-shortcuts/) and [Windows media sessions](https://learn.microsoft.com/en-us/uwp/api/windows.media.control.globalsystemmediatransportcontrolssession).
