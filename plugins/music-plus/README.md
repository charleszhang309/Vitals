# Music Plus / 音乐增强

在 Deck 插件商店安装并启用 **Music Plus**。将 `default_player` 设为 `auto`、`spotify` 或 `apple-music`。默认歌单链接 `playlist_uri` 仅供主机管理。按键覆盖值 `uri` 会保存到共享布局中，请勿填入敏感链接参数。

Install **Music Plus** from the Deck Plugin Store. Choose Auto, Spotify or Apple Music. Only host management can view and edit the default playlist link (`playlist_uri`). A button's `uri` override is saved in shared layouts. Avoid sensitive query parameters.

「打开歌单」仅供手动使用。支持下列歌单格式，Spotify ID 为 22 位字母或数字，Apple Music ID 以 `pl.` 或 `p.` 开头。成功只表示系统已接收打开请求，无法确认播放。Windows 上超时的请求仍可能稍后打开，在其返回前无法再次派发。

Open Playlist is manual only. Accepted formats are listed below. Spotify IDs have 22 alphanumeric characters. Apple Music IDs start with `pl.` or `p.`. Success confirms dispatch only. Playback depends on the OS handler. A timed-out Windows request may still open later and blocks another playlist request until it returns.

- `spotify:playlist:<id>` · `https://open.spotify.com/playlist/<id>`
- `music://playlist/<id>` · `https://music.apple.com/us/playlist/<name>/<id>` · `music://music.apple.com/us/playlist/<name>/<id>`
- 网页链接也支持 HTTP。Web links also accept HTTP.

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

在 macOS 上，Music Plus 只发送一次随机播放或 Apple Music 收藏指令，随后用约 2.5 秒确认结果。若未能确认，请先检查播放器状态再按键。

On macOS, Music Plus sends shuffle and Apple Music Favorite commands once and waits up to about 2.5 seconds for confirmation. If unconfirmed, check the player before pressing the key again.

自动模式下，Windows 优先使用当前媒体会话，其次是正在播放的会话，最后是首个会话。macOS 优先选择正在播放的应用，其次是暂停的应用，同状态优先选音乐。已停止的应用不参与控制。若两者均未播放或暂停，播放/暂停和上下曲使用系统媒体键。暂停的播放器优先于浏览器等系统媒体键目标。

In Auto, Windows uses the current session, then a playing session, then the first session. macOS prefers playing over paused, with Music first on ties. A paused player takes priority over system media keys even if a browser is playing audio. Stopped apps are ignored for controls. When neither player is playing or paused, transport uses system media keys. Windows shuffle shortcuts also require foreground Spotify.

可将 `is-playing` 用作按键状态，或将 `track`、`artist`、`player` 用作显示变量。状态按需后台刷新（播放时约 5 秒，暂停或空闲时约 15 秒），首次读取可能为空，无人读取时停止刷新。缓存满 30 秒或操作失败时清空。

Add `is-playing` as feedback or display `track`, `artist`, or `player`. On-demand background refreshes are cached for about 5 seconds while playing and 15 seconds otherwise. Initial values may be empty. Results expire after 30 seconds or a failed action. No refresh loop runs when the Deck stops reading. See [Spotify shortcuts](https://support.spotify.com/us/article/keyboard-shortcuts/) and [Windows media sessions](https://learn.microsoft.com/en-us/uwp/api/windows.media.control.globalsystemmediatransportcontrolssession).
