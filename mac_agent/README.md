# Vitals Mac agent

## macOS：签名身份变更时重新授权

从 ad-hoc 签名桌面版（macOS v3.2.2 及以前）升级到首个证书签名版时，请先退出 Vitals。在「系统设置 → 隐私与安全性」中，分别到「录屏与系统录音」和「System & App Protection Override」移除旧条目，按需添加当前的 `/Applications/Vitals.app`。授权键盘控制前请阅读下方说明。重新打开 Vitals 后，在桌面设置确认权限。后续使用同一签名身份的更新可以沿用这些授权。

本机也可以使用自己的身份构建，从仓库根目录运行以下命令。

```sh
./desktop/scripts/create_signing_identity.sh
./desktop/scripts/build_macos.sh
```

构建脚本会验证本机登录钥匙串中的 **Vitals Local Signing** 私钥不可导出，且签名权限仅授予 `codesign`。第一次安装用自己的身份签名的版本时，需要重新授权一次。独立 LaunchAgent 的权限仍由其虚拟环境中的 Python 可执行文件承担。

## macOS 键盘控制（高级功能，需主动开启）

每台 Mac 的 Deck 键盘控制默认关闭。打包版可从菜单栏「Deck 键盘控制」打开本机桌面设置，完成风险确认后开启；已开启时，菜单项可直接关闭。开关控制快捷键、预设和文本输入。打开网址、保持唤醒和写入剪贴板均无需此授权。

**开启前请了解系统授权范围。** macOS 27.3 的完整「System & App Protection Override」授权允许应用读取、更改、删除及导出全部数据（含其他账户的数据），以你的身份浏览网站，监控按键和窗口（包括后台窗口），并控制 Mac 设置和应用。Vitals 会执行主中心发来的按键。任何能访问主中心的受控设备都可能被用来操控这台 Mac。[Apple 授权说明](https://support.apple.com/en-us/149699)

仅在可信网络启用。使用 **Tailscale Serve**，严禁使用 Funnel。将 Tailscale ACL 或授权规则限制为自己的设备，切勿共享主中心节点或配对 Token。仅通过 Serve 访问时，建议将 Hub 绑定到回环地址，关闭直接网络入口。[Tailscale Serve 文档](https://tailscale.com/docs/features/tailscale-serve)

撤销打包版权限时，先在该 Mac 关闭「Deck 键盘控制」，再从「系统设置 → 隐私与安全性 → System & App Protection Override」移除 Vitals，或执行 `tccutil reset PostEvent org.vitals.desktop`。按键调度日志位于 `~/Library/Logs/vitals-input.log`，单文件最大 1 MiB，保留一个轮转副本。文本片段仅记录长度。

独立 LaunchAgent 使用它的虚拟环境 Python 可执行文件作为系统授权条目。从仓库根目录用该 LaunchAgent 的 Python 执行：

```sh
mac_agent/.venv/bin/python -m mac_agent.keyboard_policy status
mac_agent/.venv/bin/python -m mac_agent.keyboard_policy enable
mac_agent/.venv/bin/python -m mac_agent.keyboard_policy disable
```

`enable` 会显示完整风险说明，输入 `YES` 才保存。本机设置与打包版使用同一个权限文件（仅所有者可读写）。撤销独立代理的权限时，先执行 `disable`，再从「系统设置 → 隐私与安全性 → System & App Protection Override」移除该虚拟环境的 Python 条目。


## macOS 截图权限

在 Vitals 桌面设置的「屏幕录制」中申请权限，再到「系统设置 → 隐私与安全性 → 录屏与系统录音」允许 Vitals 并重新打开应用。若系统没有弹出授权提示，申请按钮会打开该设置页。列表中没有 Vitals 时，可用添加按钮选择 `/Applications/Vitals.app`。控制页的截图只检查权限。

如果重新添加 Vitals 后截图仍失败，先完全退出 Vitals，运行 `tccutil reset ScreenCapture org.vitals.desktop`，再重新打开 Vitals，从桌面设置申请授权。

在登录后的 Mac 会话运行。每 3 秒向 Vitals 上报 CPU、内存、磁盘、网速、内存占用最高的 5 个进程、电池、系统音量及 Music / Spotify 状态。每 30 秒同步选定的 Apple 提醒事项列表。

新版中心端通过 SSE 实时下发指令。Mac 执行后立即回报结果，并单独上报变化的控制状态。切歌回报表示播放器已接收操作。新曲目由独立线程在播放器状态更新后上报，硬件仍每 3 秒采集一次。指令流断开时按 1、2、5 秒退避重连，心跳仍可接收排队中的指令。升级中心端和 Mac Agent 后启用实时通道。

## macOS 勿扰快捷指令与自定义文件夹

在受控的 Mac 上，可用 `~/Library/Application Support/org.vitals.desktop/macos-controls.json` 配置本机的勿扰快捷指令和文件夹。

```json
{
  "dnd_shortcut": "Toggle Do Not Disturb",
  "deck": {
    "folders": [{"id": "projects", "path": "/absolute/path/to/projects"}]
  }
}
```

`dnd_shortcut` 对应在 macOS「快捷指令」中已创建的切换勿扰模式指令。设置为开启或关闭时，Vitals 会先检查当前状态，只在需要切换时运行该指令。远程自定义文件夹要求 Windows Hub 的 `deck.folders` 和受控 Mac 都配置同一个 ID。文件夹路径由各端在本机解析。

## 安装和配置

Vitals 2.1 桌面应用可在菜单栏选择「配置桌面模式…」并切换为「远程（Remote）」。输入主机的 HTTPS 地址及配对令牌后，桌面应用会打开远程网页并管理内置 Mac agent。此方式使用系统默认提醒事项列表。已有独立 LaunchAgent 的用户切换前应先停用旧登录项，避免两个 agent 同步同一个列表。

以下安装方法适用于单独运行 Mac agent。

需要 macOS、Python 3.10 或更新版本。请先在 Windows 部署同版本的后端和前端，再升级 Mac agent。Windows 端的 `config.json` 必须设置 `agents.token`。从仓库根目录执行以下命令。

```bash
(umask 077; cp -n mac_agent/config.example.json mac_agent/config.json)
```

| 字段 | 用途 |
| --- | --- |
| `server_url` | Windows Vitals 的 Tailscale HTTPS 地址，例如 `https://<your-device>.<your-tailnet>.ts.net`。 |
| `token` | 和 Windows `agents.token` 相同的密钥。 |
| `device_id` | 同一台 Mac 使用固定 ID，默认 `macbook`。 |
| `device_name` | 网页上的设备名称，默认 `MacBook`。 |
| `reminders_list` | 精确的 Apple 列表名。`null` 使用系统的默认提醒事项列表。 |

填好后执行 `./mac_agent/install_launchd.sh`。脚本建立 `mac_agent/.venv`，安装依赖并加载当前用户的 LaunchAgent。此后在 macOS 登录时自动启动。请保留仓库在安装时的位置。日志写入 `~/Library/Logs/vitals-mac-agent.log`。

首次访问提醒事项、Music 或 Spotify 时，允许 macOS 的自动化请求。如果后台进程没有显示权限请求，可在 Terminal 前台运行 `mac_agent/.venv/bin/python mac_agent/agent.py --sync-reminders-once` 检查。请用下方的 `bootout` 暂停登录项后再运行该命令，避免两个进程同时同步。通知由 macOS 通知设置控制。

```bash
# 暂停本次登录会话的 agent
launchctl bootout "gui/$(id -u)/com.vitals.mac-agent"

# 只采集本机快照
mac_agent/.venv/bin/python mac_agent/agent.py --sample

# 同步一次并退出
mac_agent/.venv/bin/python mac_agent/agent.py --sync-reminders-once

# 重新加载登录项
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.vitals.mac-agent.plist"
```

卸载时先运行 `bootout`，再删除 `~/Library/LaunchAgents/com.vitals.mac-agent.plist`。

## 硬件与快捷控制

- 磁盘显示主盘 Macintosh HD 和挂载到 /Volumes 的实体外接设备。电池循环次数、最大容量与可用的电池温度每 5 分钟更新一次。网络详情显示本机网卡及 Tailscale 地址。
- 「息屏锁屏」运行 pmset displaysleepnow。要在息屏后立即要求密码，请在 macOS「系统设置 → 锁定屏幕」将相应的密码等待时间设为「立即」。「休眠」使用 pmset sleepnow。
- 「保持唤醒」只管理此 Agent 启动的 caffeinate。关闭或退出 Agent 时释放其防休眠和防熄屏断言。
- 安装 Homebrew 的 switchaudio-osx 后，Agent 会识别标准安装路径并显示可选输出设备。外接设备的音量由硬件控制时，输出设备菜单仍可用。

## 隔空剪贴板

```bash
mac_agent/.venv/bin/python mac_agent/clipboard.py push
mac_agent/.venv/bin/python mac_agent/clipboard.py pull
```

`push` 优先读取剪贴板中的图片并以 PNG 上传，或发送纯文字。`pull` 按创建时间选取最新一条文字，跳过文件及排序在前的旧置顶条目。两条命令成功后都会请求系统通知。也可在远程控制页选择「推送剪贴板」。绑定 Raycast、快捷指令或键盘快捷键时，用虚拟环境 Python 和 `clipboard.py` 的绝对路径。

## 提醒事项与网页控制

- 首次同步会上传选定列表中已有的提醒事项，也会把 Vitals 中待同步的待办写入该列表。可先使用专用测试列表。每个中心端应由一份 Mac agent 负责这个列表。两端的时钟需要同步。
- 同步字段为标题和完成状态，支持两端新增、勾选、取消勾选和删除。Vitals 标题上限是 200 字符。Windows 创建的提醒事项在备注首行保存用于重试和去重的 Vitals ID，请保留该行。同步状态保存在 `~/Library/Application Support/Vitals Mac Agent/`。
- 在 Vitals 的「控制」页选择 `MacBook`。播放器同时运行时，优先控制正在播放的应用，其次是暂停的应用。展开「正在播放」可查看专辑封面、进度和可匹配的 AMLL 歌词。封面压成最长边 512 px 的 JPEG，中心端只在缺少当前版本时请求上传。Mac 实际进入系统休眠后，网页会将它标为离线。休眠指令的回报可能在设备唤醒后送达。
- 心跳或提醒事项请求返回 404 时，检查 Windows 是否已运行 Part A。401 表示密钥不匹配，503 表示中心端尚未配置密钥。

## 测试

在仓库根目录运行以下命令。

```bash
mac_agent/.venv/bin/python -m unittest discover -s mac_agent/tests -v
```
