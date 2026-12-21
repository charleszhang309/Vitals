# VS Code / Cursor

在 Deck 插件商店安装并启用 **VS Code / Cursor**。设置 `editor`（`code` 或 `cursor`）和可选的 `workspace_path`，按键上的 `path` 可覆盖默认路径。工作区必须是主中心电脑上的现有绝对文件夹路径（也支持 `~`）。

Install and enable **VS Code / Cursor** from the Deck Plugin Store. Select `code` or `cursor` and optionally set `workspace_path`. An individual Open Workspace button can override it with `path`. Use an existing absolute local directory or a path starting with `~`.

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

快捷键发送到主中心前台窗口，使用默认键位（标点按键采用标准美式键盘位置）。macOS 需要启用 Vitals 的 Deck 键盘控制权限。Windows 直接运行安装目录中的 CLI 入口，macOS 使用 PATH 中的 CLI 或 Applications 内的应用程序。自定义键位、语言布局和编辑器焦点可能影响执行结果。

Keyboard actions use the Hub's foreground window and default keybindings (US punctuation positions). Enable Deck keyboard control on macOS. The Windows launcher invokes the installed CLI entry point directly, and macOS finds the CLI in PATH or Applications. See the [official default keybindings](https://code.visualstudio.com/docs/reference/default-keybindings) and [CLI reference](https://code.visualstudio.com/docs/configure/command-line).
