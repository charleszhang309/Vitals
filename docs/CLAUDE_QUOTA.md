# Claude Code quota

Vitals can show the 5-hour and 7-day windows that Claude Code supplies to a
[status line](https://code.claude.com/docs/en/statusline#available-data).
This uses the documented local interface. Claude Code owns its OAuth session.
Vitals never opens the credentials file or the login keychain.

1. On the Hub, save [claude_quota.py](../backend/claude_quota.py) somewhere
   permanent. The bridge uses the Python 3 standard library.
2. To use the bridge as your Claude Code status line, open your Claude Code
   user settings and set `statusLine` to the following object. Use your actual
   Python executable and absolute script paths. On Windows, forward slashes
   work in JSON paths.

   ```json
   {
     "type": "command",
     "command": "\"/path/to/python\" \"/path/to/claude_quota.py\""
   }
   ```

   If you already use a Python status line, keep it and call
   `write_status(data, snapshot_path())` from this module with the parsed
   Claude status payload. Its return value can be ignored.
3. After the next response in a Claude Code session with a supported
   subscription, the bridge saves only the used percentages and reset times to
   `~/.claude/vitals-quota.json`. When using `CLAUDE_CONFIG_DIR`, configure the
   same directory for both Claude Code and Vitals. Successful reads are cached
   for ten minutes. After a missing or unusable snapshot Vitals retries in 24
   hours, or immediately on the next Hub restart. Expired windows are hidden.

To disconnect, remove the status-line integration and delete the snapshot.
The existing Claude Code token activity heatmap works independently.

## 中文

将上面的脚本保存在主中心，用本机 Python 3 运行，并在 Claude Code 的用户设置中配置
`statusLine`。已有 Python 状态栏可在原脚本中调用 `write_status`。首次成功收到
Claude Code 返回的额度后，Vitals 会展示 5 小时／7 天剩余百分比。窗口可独立缺失或
过期。仅缓存百分比及重置时间；无需填写账号密钥。若主中心此前未读到有效文件，
可重启 Vitals 立即重新读取。
