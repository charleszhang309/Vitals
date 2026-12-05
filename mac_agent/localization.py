"""Language used by notifications from the agent and its one-shot CLIs."""

import json
import locale
import os
from pathlib import Path


EN = {
    "设备配对需要主机授权": "Device pairing needs host authorization",
    "macbook 配对冲突，请检查每台 Mac 的设备 ID": "macbook pairing conflict: check the device ID on each Mac",
    "已发送到 Vitals 中转站": "Sent to the Vitals scratchpad",
    "已复制中转站最新文字": "Copied the latest scratchpad text",
}


def t(message):
    default = Path.home() / "Library/Application Support/org.vitals.desktop"
    path = Path(os.environ.get("VITALS_DESKTOP_HOME", default)) / "desktop-language.json"
    try:
        language = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        language = "auto"
    if language not in ("en", "zh-CN"):
        try:
            from Foundation import NSLocale
            language = str(NSLocale.preferredLanguages()[0])
        except (ImportError, IndexError):
            language = locale.getlocale()[0] or "en"
    return message if language.lower().startswith("zh") else EN.get(message, message)
