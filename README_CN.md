<div align="center">

[English](README.md) | **简体中文**

# Vitals

**跨平台个人状态台、多设备控制中心与无线 Studio Deck**

集「今日概览 Bento 小组件」「Windows & MacBook 实时硬件监控与远程控制」「iPad / iPhone 无线 Deck 与插件商店」「Apple Music 风格全屏播放与 AMLL 动态歌词」「跨设备中转站」「可选记账与 AI 管家」于一体，本地优先、零订阅、MIT 开源。

![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20iPadOS%2FiOS-0078D6?style=flat-square)
![Desktop](https://img.shields.io/badge/Desktop-Tauri%20v2-FFC131?style=flat-square&logo=tauri&logoColor=black)
![Backend](https://img.shields.io/badge/Backend-FastAPI%20%2B%20SQLite-009688?style=flat-square&logo=fastapi&logoColor=white)
![Frontend](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Vite-61DAFB?style=flat-square&logo=react&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-34C759?style=flat-square)

</div>

## macOS：签名身份变更时重新授权

从 ad-hoc 签名的 macOS 版本（v3.2.2 及以前）更新到首个证书签名版时，需要给新版 Vitals 授权一次。先退出 Vitals，打开「系统设置 → 隐私与安全性」。按需在「录屏与系统录音」和「System & App Protection Override」中分别移除旧条目，再添加当前的 `/Applications/Vitals.app`。授权键盘控制前请阅读下方说明。重新打开 Vitals 后，可在桌面设置确认权限。后续使用同一签名身份的更新可以沿用这些授权。

### 本机构建与公开版本签名

如需使用自己的签名身份构建，可在仓库根目录运行以下命令。

```sh
./desktop/scripts/create_signing_identity.sh
./desktop/scripts/build_macos.sh
```

脚本会验证本机登录钥匙串中的 **Vitals Local Signing** 私钥不可导出，且签名权限仅授予 `codesign`。macOS 可能提示限制密钥访问和信任公开的代码签名证书。首次切换到自己的签名身份时需要授权一次。设置 `APPLE_SIGNING_IDENTITY=-` 可指定 ad-hoc 签名。

公开 macOS 版本应在签名 Mac 上用 `APPLE_SIGNING_IDENTITY='Vitals Local Signing'` 构建，并核对公开证书的 SHA-256 指纹与前次发布一致。发布签名后的应用和 DMG 即可。包内的公开证书只包含通用名称 `Vitals Local Signing`，私钥留在签名 Mac 的登录钥匙串。macOS 构建会检查 Mach-O 文件及打包后的 Python 内容中是否含有本机构建路径或账户名。

Claude Code 用户可连接本机[额度状态栏](docs/CLAUDE_QUOTA.md)，在 AI 用量组件查看 5 小时与 7 天窗口余量。

## AI 任务状态

在主机的「设置 → 主机配置」中开启「AI 任务状态」，再在今日概览的「编辑布局」中显示「AI 任务」卡片。卡片跟随概览所选设备，显示需要你处理以及正在运行的任务。打开详情可按工具或设备筛选近期的 Codex 和 Claude Code 任务，列表会标出推断的等待或中断状态。

Vitals 在内存中保存任务状态快照，默认保留已完成或失败的任务 12 小时。任务标题取自第一条用户消息的简短片段，项目名只显示目录名。可为各台设备选装 Claude Code 钩子以识别批准请求。Vitals 添加条目前会备份已有的 `~/.claude/settings.json`，关闭后只移除 Vitals 自己的条目。

## Windows 外设电量

Vitals 仅显示当前已连接设备的蓝牙电量。默认隐藏手机。在主中心配置中将 `peripherals_include_phones` 设为 `true` 后，可显示已连接的手机。电脑与免提音频网关始终隐藏。十分钟内没有新采样的电量记录会过期。

`peripherals_vendor_hid` 控制 Logitech HID++ 2.0、Razer 和 ROG OMNI 支持型号的只读电量查询。雷蛇支持 Viper V4 Pro，以及首槽连接 Basilisk V4 Pro、第二槽无配对设备的 Mouse Dock V2 Pro。通过 Dock 可读取电量，充电状态未知。BlackShark V2 Pro（2023）接收器暂未纳入查询白名单。设备以实际型号显示，每分钟最多通过共享句柄查询一次。设备休眠或接收器被占用时，电量可能暂时消失。

Logitech 设备若仅上报电压或电量档位，百分比显示为不可用。ROG OMNI 仅查询有实机记录的型号，包括 Azoth、Azoth X、Azoth Extreme SE、Strix Morph 96 Wireless 和 Keris II Ace。

## macOS 键盘控制（高级功能，需主动开启）

每台 Mac 的 Deck 键盘控制默认关闭。打包版在该 Mac 的 Vitals 桌面设置中确认风险后开启，已开启时可从菜单栏直接关闭。独立代理使用[本机命令行](mac_agent/README.md#macos-键盘控制高级功能需主动开启)。开关控制快捷键、预设和文本输入。打开网址、保持唤醒和写入剪贴板均无需此授权。

**开启前请了解系统授权范围。** macOS 27.3 的完整「System & App Protection Override」授权允许应用读取、更改、删除及导出全部数据（含其他账户的数据），以你的身份浏览网站，监控按键和窗口（包括后台窗口），并控制 Mac 设置和应用。Vitals 会执行主中心发来的按键。任何能访问主中心的受控设备都可能被用来操控这台 Mac。[Apple 授权说明](https://support.apple.com/en-us/149699)

仅在可信网络启用。使用 **Tailscale Serve**，严禁使用 Funnel。将 Tailscale ACL 或授权规则限制为自己的设备，切勿共享主中心节点或配对 Token。仅通过 Serve 访问时，建议将 Hub 绑定到回环地址，关闭直接网络入口。[Tailscale Serve 文档](https://tailscale.com/docs/features/tailscale-serve)

撤销打包版权限时，先在该 Mac 关闭「Deck 键盘控制」，再从「系统设置 → 隐私与安全性 → System & App Protection Override」移除 Vitals，或执行 `tccutil reset PostEvent org.vitals.desktop`。按键调度日志位于 `~/Library/Logs/vitals-input.log`，单文件最大 1 MiB，保留一个轮转副本。文本片段仅记录长度。

屏幕截图使用独立的「系统设置 → 隐私与安全性 → 录屏与系统录音」权限。


---

## 界面预览

| Vitals Deck（无线触控台） | 今日概览（Bento 小组件） |
| :---: | :---: |
| ![Vitals Deck](docs/screenshots/deck.png) | ![今日概览](docs/screenshots/today.png) |

| 跨设备控制与双层音频 | 全屏播放与 AMLL 动态歌词 |
| :---: | :---: |
| ![控制中心](docs/screenshots/control.png) | ![全屏歌词](docs/screenshots/lyrics.png) |

---

## 使用前提（跨设备 / iPad / iPhone 访问）

如果仅在本机使用，直接安装桌面版即可访问 `http://127.0.0.1:3993/`。  
如需 **在 iPad、iPhone、MacBook 上跨设备通过受信任的 HTTPS 安全访问**（全程免费、私有加密组网、无需公网 IP 或端口映射），请先完成 3 步 **Tailscale 准备**：

1. **安装并登录 Tailscale**：在你的主中心电脑（Windows 或 Mac）以及 iPad / iPhone / 从机设备上安装 [Tailscale](https://tailscale.com/download)，使用同一个账号登录。
2. **开启 MagicDNS 与 HTTPS 证书**：
   - 登录 [Tailscale Admin Console → DNS](https://login.tailscale.com/admin/dns)；
   - 打开 **MagicDNS**；
   - 向下滚动点击 **Enable HTTPS**。
3. **完成**：随后在 Vitals 桌面版的「一键自动配置向导」中点一下按钮，即可自动启用 `tailscale serve --bg 3993` 并生成专属 `https://<your-device>.<your-tailnet>.ts.net/` 地址（附带手机/iPad 扫码二维码）。

---

## 快速开始

### 方式一：桌面版一键安装（推荐，无需配置 Python / Node.js）

1. 前往 **[GitHub Releases](https://github.com/charleszhang309/Vitals/releases/latest)** 下载对应系统的安装包：
   - **Windows (x64)**：`Vitals_x.x.x_x64-setup.exe`（推荐）或 `.msi`
   - **macOS (Apple Silicon)**：`Vitals_x.x.x_aarch64.dmg`（将 `Vitals.app` 拖入「应用程序」）
   - *(注：当前开源安装包为本地签名、未经过 Apple/EV 公证，首次运行如遇系统提示，请选择「仍要运行 / 仍要打开」。)*
2. **首次启动「一键自动配置向导」**（支持右上角即时切换中/英文）：
   - **作为主中心（Hub）**：点击「一键自动配置」，自动启用 Tailscale HTTPS、匹配城市天气与时区、生成多设备配对 Token。
   - **作为远程客户端（从机）**：填入主中心 HTTPS 地址与配对 Token，即可同步全部数据并在后台托管轻量控制 Agent。
3. **原生顶栏与托盘常驻**：Windows 采用无边框一体化顶栏，macOS 采用原生 Overlay 交通灯并支持「隐藏 Dock 图标」与「开机自启动」；关闭窗口后释放 WebView 内存并常驻托盘/菜单栏。

---

### 方式二：源码手动部署与 `config.json`

<details>
<summary>展开查看源码安装与手动配置说明</summary>

#### 1. 环境要求
- **Windows 10/11** 或 **macOS 13+**
- **Python 3.10+**
- **Node.js 20.19+** 或 **22.12+**

#### 2. 一键脚本启动
- **Windows**：在项目根目录运行 `.\start_service.bat`
- **macOS**：在项目根目录运行 `./start_service.sh`

脚本会自动创建 `.venv`、安装依赖、复制 `config.example.json` 为 `config.json`、构建前端产物至 `backend/static/` 并启动服务（默认监听 `0.0.0.0:3993`）。

#### 3. `config.json` 核心配置项
*(桌面版用户可直接在「个性化设置 → 主机配置」图形化修改，无需手改 JSON。)*
- `weather`：`city_name`、`latitude`、`longitude`（Open-Meteo 免 Key）。
- `health`：`timezone`（如 `America/Toronto`）、可选 `export_dir` 与 `ingest_token`。
- `calendar.sources`：支持 `icloud`（CalDAV + App 专用密码）、`google` / `outlook`（OAuth Refresh Token）双向读写，以及只读 `.ics` 订阅。
- `ai`：`enabled`、`api_key`、`model`。编辑 `backend/agent.md` 可热加载自定义人设。
- `webhook`：`kind: "bark"`、`bark_url_template`、`daily_briefing_time`。
- `agents.token`：远程设备配对密钥。
- `launchers`：白名单快捷启动项。

#### 4. 手动开启 Tailscale Serve HTTPS
```bash
tailscale serve --bg 3993
tailscale serve status
```

请打开 Serve 输出的完整 HTTPS 地址，例如 `https://<host>.<tailnet>.ts.net/`。Tailscale 的 TLS 证书覆盖完整域名。MagicDNS 短名仅适用于 HTTP，例如主中心监听 Tailscale 网卡时可用 `http://<host>:3993/`。[Tailscale HTTPS 证书说明](https://tailscale.com/docs/how-to/set-up-https-certificates)

</details>

---

## 核心功能

### 1. Vitals Deck（Studio Glass 与插件商店）
点击顶栏四宫格按钮进入 Deck（尤其适合横屏放在桌边的 iPad PWA 全屏使用）：
- **玻璃键帽与自定义封面**。混合布局 `1×1` 标准键和 `2×1` 宽键，从图标库选择矢量图标，或上传 PNG、JPG、WebP、SVG 封面跨设备同步。
- **触控条**。调节目标主机的扬声器和麦克风音量，也可快速静音、播放、暂停或切歌。左右滑动板面即可切换场景。
- **四种按键形态**：触发键、双态开关键、实时信息键（CPU/GPU 温度、专注倒计时、AI 额度、AI 任务）、场景分页与文件夹（支持 `3×2` 至 `6×3` 网格、拖拽排序与 JSON 导入导出）。
- **AI 任务**用独立的 1×1 按键显示 Codex 和 Claude Code 的任务状态。轻点可查看任务列表。如果只有一项任务需要你处理，且它是你有权访问的 Vitals 托管 Codex 任务，轻点会直接打开该任务。按键不会代你批准请求。
- **临时切换目标主机**：进入 Deck 后可临时切换控制 Windows 或 MacBook，退出 Deck 时自动切回默认主机。
- **内置通用动作引擎**：
  - 跨平台**全局快捷键与文本片段**（Windows `SendInput`，macOS `CGEvent`，需在 Mac 本机开启 Deck 键盘控制并授予 PostEvent 权限）。
  - **系统桌面预设**：切换虚拟桌面（`Ctrl+Win+←/→` / `Ctrl+←/→`）、分屏、`Win+Tab`、调度中心、新建/关闭虚拟桌面等。
  - **一键多动作宏（Multi-Action）**、**HTTP Webhook**（需先在主机 `config.json` 注册白名单 URL）及全部 Vitals 原生控制动作。
- **跨端插件商店与开放底座（`plugins/`）**：
  - 在运行主中心的电脑上，通过已配对的主机会话安装官方或 GitHub ZIP 插件、启停插件并保存 OBS 连接等配置。
  - 首发内置两款跨平台官方插件：**OBS Studio**（9 个动作 + 录屏红点/推流/场景实时反馈）与 **DaVinci Resolve**（14 个剪辑/调色/页面切换动作，自动适配 `Ctrl` / `Cmd`）。
  - 开发者可参考 [Deck Plugin SDK](plugins/README.md) 快速编写自定义插件。

### 2. 多设备控制中心与三档智能采样
- **Windows & MacBook 无缝切换**：离线设备在控制页自动隐藏，出站 SSE 毫秒级指令通道。
- **精准硬件监控与三档智能采样**（「个性化设置 → 系统状态」）：
  - **智能（Smart，默认）**：前台可见且正在活跃查看监控/控制/Deck 时每 **1 秒**采样（切回前台立即唤醒）；停留在今日/中转站或切至后台时自动降为 **5 秒**；所有客户端窗口均关闭仅托盘驻留时自动降为 **15 秒**巡检。
  - **实时（Live）**：固定 **1 秒**采样。
  - **节能（Eco）**：固定 **5 秒**采样。
- **主机快捷控制与「看一眼屏幕」**：电源模式切换、锁屏/息屏、休眠、保持唤醒、定时关机、白名单快捷启动，以及按需远程截屏预览（Mac 首次使用需在系统设置中授予 `Vitals` 录屏权限）。
- **双层音频 & AMLL 全屏歌词**：独立控制扬声器输出与麦克风输入设备/音量/静音；跨播放器媒体控制与 Apple Music 风格全屏动态歌词。

### 3. 今日概览、效率工具与中英双语
- 点击顶栏放大镜，或在输入框外按 **Ctrl+K**（Mac 用 **⌘K**）打开「快速跳转」。可搜索页面、已显示的概览卡片，以及编辑布局、个性化设置、壁纸和系统状态。用 ↑ 和 ↓ 选择，按 Enter 打开，按 Esc 退出。
- 在「今日概览」点击本机或在线远程设备的读数可进入硬件监控。离线远程设备会标明状态并显示最后收到的读数，硬件监控入口会隐藏。本机趋势线只显示最近一段连续采样。点击日期旁的「编辑布局」可以在屏幕安全区内调整卡片。新布局默认加宽天气和日历，升级时沿用原来的布局。
- 在「中转站」可以同时按关键词和分类查找记录。切换页面时，未保存的文字会暂存在内存中，刷新或关闭界面后会丢失。
- **全站中/英双语**：支持在「个性化设置 → 外观」或首次配置向导随时切换 **跟随系统 / 简体中文 / English**，日期、星期与数字格式同步联动。
- **可自由定制的 Bento 网格**：支持单独开关卡片（账单默认关闭，按需开启）、排序与 `1×1` / `2×1` 宽卡切换：
  - **天气**（Open-Meteo、AQI、24 小时曲线与 7 天预报）。
  - **健康三圆环**（支持 iPhone *Health Auto Export v2* 与 Android *HCGateway / Health Sync / Tasker*）。
  - **双向日历**（iCloud CalDAV、Google Calendar、Outlook、`.ics`）。
  - **AI 用量热力图**（自动识别本机 Codex CLI 5h/7d 额度与 Claude Code 近 12 周用量）。
  - **待办微习惯 / 倒数日 / 汇率走势 / 全屏专注时钟 / 跨设备中转站**（支持置顶与即时搜索、前端预览 PDF/DOCX/XLSX/CSV）。
  - **可选账单与订阅**：支持自定义多币种与默认本位币、月度预算进度条（80%/100% 变色预警）、Bark 续费提醒及 iPhone Apple Pay 快捷指令自动入账。

---

## 手机端联动指南（iPhone / Android）

<details>
<summary>1. iPad / iPhone PWA 全屏 App 与 Apple Pay 自动记账</summary>

- **添加到主屏幕**：连上 Tailscale 后，用 Safari 打开 `https://<your-device>.<your-tailnet>.ts.net/` → 分享 → **添加到主屏幕**，即可像原生 App 一样全屏打开 Deck 与仪表盘。
- **Apple Pay 自动记账（iOS 17+ 快捷指令）**：在「快捷指令 → 自动化 → 交易（立即运行）」添加「获取 URL 内容」：`POST` JSON（`amount`、`merchant`、`card`）至 `https://<your-device>.<your-tailnet>.ts.net/api/expenses/ingest`。

</details>

<details>
<summary>2. 健康数据导入（Apple Health & Android Health Connect）</summary>

- **iPhone（Health Auto Export）**：配置 REST API（`JSON / Version 2`）推送至 `https://<your-device>.<your-tailnet>.ts.net/api/health/ingest`。
- **Android**：使用 **HCGateway** 或 **Tasker + Health Connect** 直推 `/api/health/ingest`，或通过 **Health Sync** 导出至本地 `health.export_dir`。

</details>

---

## 致谢（Credits）

- [Tauri](https://v2.tauri.app/) — 轻量级跨平台桌面应用框架
- [Bitfocus Companion](https://github.com/bitfocus/companion) & [Macro Deck](https://github.com/Macro-Deck-App/Macro-Deck) — Action / Feedback / Variable 插件模型设计参考
- [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) — Windows 硬件传感器数据
- [AMLL (applemusic-like-lyrics)](https://github.com/amll-dev/applemusic-like-lyrics) — Apple Music 风格动态歌词渲染
- [LRCLIB](https://lrclib.net/) & [Open-Meteo](https://open-meteo.com/) — 开放歌词库与天气/空气质量/地理编码 API
- [TaskBarWidget](https://github.com/NoctisWang528/TaskBarWidget) — 多源歌词匹配与 AI 用量热力图参考
- [FastAPI](https://fastapi.tiangolo.com/)、[React](https://react.dev/)、[Vite](https://vite.dev/)、[ECharts](https://echarts.apache.org/)、[Framer Motion](https://www.framer.com/motion/)、[Lucide](https://lucide.dev/)、[PyWinRT](https://github.com/pywinrt/pywinrt)、[pycaw](https://github.com/AndreMiras/pycaw)

---

## License

本项目采用 [MIT License](LICENSE) 开源协议。
