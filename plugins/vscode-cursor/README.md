# VS Code / Cursor

在 Deck 插件商店安装并启用 **VS Code / Cursor**。设置 `editor`（`code`、`code-insiders` 或 `cursor`）和可选的 `workspace_path`。工作区须为主中心电脑上已存在的本地文件夹，使用绝对路径或 `~`。默认路径仅供主机管理，按键覆盖值 `path` 会保存在共享布局中，请避免填写私密路径。

Install and enable **VS Code / Cursor** from the Deck Plugin Store. Select `code`, `code-insiders` or `cursor`. Set the optional `workspace_path` to an existing local directory on the Hub using an absolute path or `~`. Only host management can view and edit the default. Button overrides (`path`) are saved in shared layouts, so keep private paths out of buttons.

| Action / 动作 | Windows | macOS | Icon / 图标 |
| --- | --- | --- | --- |
| Toggle terminal / 切换终端 | Ctrl+&#96; | Ctrl+&#96; | ⌨ |
| Toggle sidebar / 切换侧栏 | Ctrl+B | Cmd+B | ▤ |
| Command palette / 命令面板 | Ctrl+Shift+P | Cmd+Shift+P | ⌘ |
| Quick open / 快速打开 | Ctrl+P | Cmd+P | 🔎 |
| Split editor / 拆分编辑器 | Ctrl+\ | Cmd+\ | ◫ |
| Run build task / 运行构建任务 | Ctrl+Shift+B | Cmd+Shift+B | ▶ |
| Format document / 格式化文档 | Shift+Alt+F | Shift+Option+F | ⇥ |
| Global search / 全局搜索 | Ctrl+Shift+F | Cmd+Shift+F | 🔍 |
| Toggle comment / 切换行注释 | Ctrl+/ | Cmd+/ | 💬 |
| Open workspace / 打开工作区 | Editor CLI | Editor CLI | 📁 |

请先将所选编辑器切换到主中心前台，否则不会发送快捷键。标点按键采用标准美式键盘位置。macOS 需要启用 Vitals 的 Deck 键盘控制权限。Windows 直接运行安装目录中的 CLI。macOS 优先按应用标识符查找，再尝试 PATH 和常用安装目录，并检查 CLI 所属的应用。自定义键位、语言布局和编辑器焦点可能影响执行结果。

Bring the selected editor to the foreground on the Hub first. Shortcuts are blocked if another app is active. They use default bindings and US punctuation positions. Enable Deck keyboard control on macOS. Windows runs the installed CLI directly. macOS looks up the bundle ID first, then tries PATH and common installation folders. It checks that the resolved CLI belongs to the selected app. See the [official default keybindings](https://code.visualstudio.com/docs/reference/default-keybindings) and [CLI reference](https://code.visualstudio.com/docs/configure/command-line).
