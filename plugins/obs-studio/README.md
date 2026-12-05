# OBS Studio

将 `obs-studio` 目录放在 Vitals 主中心配置目录的 `plugins/` 下，把 `obs-studio` 加入主中心 `config.json` 的 `deck.enabled_plugins`，然后重启主中心。在 OBS 的「工具 → WebSocket 服务器设置」中启用 WebSocket 服务器。

在主中心电脑已配对的主机会话中打开 Deck 插件设置，填写 OBS 地址、端口和密码。默认地址为 `127.0.0.1:4455`。以下为连接同一 tailnet 上 OBS 的示例。

```json
{
  "host": "100.64.1.25",
  "port": 4455,
  "password": "替换为 OBS WebSocket 密码"
}
```

`host` 可填回环地址，或本机 Tailscale 列出的对端 IP / MagicDNS 名称。Vitals 通过已验证的对端地址连接 OBS。

- 切换场景时填写 OBS 中的完整场景名。静音动作填写音频源名。显示或隐藏画面源时填写源名，场景名留空则使用当前节目场景。
- 为 Deck 按键选择「录屏状态」可在录屏时显示 🔴。也可选择「推流状态」「当前节目场景」或「OBS 连接状态」。录屏、推流及当前节目场景也可作为变量使用。状态按 Deck 现有的轮询节奏更新。
- 断连时状态读数清空，「OBS 连接状态」显示离线。动作结果包含连接提示，可通过 Deck API 读取。之后的状态轮询或按键操作会尝试重新连接。

协议参考见 [OBS 官方 obs-websocket v5 文档](https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md)。
