"""读取内置角色说明与用户保存的覆盖文件。"""

import logging
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import HTTPException

from .scratchpad import check_local_path


logger = logging.getLogger(__name__)
AGENT_PATH = Path(__file__).with_name("agent.md")
OVERRIDE_NAME = "agent.override.md"
MAX_INSTRUCTIONS_BYTES = 32 * 1024


def validate_instructions(content):
    data = content.encode("utf-8")
    if not content.strip() or len(data) > MAX_INSTRUCTIONS_BYTES:
        raise ValueError("AI 指令不能为空，且不能超过 32 KiB（UTF-8）。")
    return data


def read_override(path):
    if not check_local_path(path, missing_ok=True):
        return None
    with path.open("rb") as stream:
        data = stream.read(MAX_INSTRUCTIONS_BYTES + 1)
    content = data.decode("utf-8")
    validate_instructions(content)
    return content


def default_instructions():
    try:
        return AGENT_PATH.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        logger.warning("未能读取 agent.md，使用 Vitals 默认回复规则。")
        return ""


class AgentInstructions:
    def __init__(self, store):
        self.path = store.database.with_name(OVERRIDE_NAME)
        self.lock = store.files_lock

    def _response(self):
        default = default_instructions()
        custom = read_override(self.path)
        return {"content": default if custom is None else custom, "customized": custom is not None,
                "default_content": default, "max_bytes": MAX_INSTRUCTIONS_BYTES}

    def get(self):
        with self.lock:
            try:
                return self._response()
            except (OSError, ValueError):
                raise HTTPException(409, "无法读取已保存的 AI 指令。") from None

    def effective(self):
        try:
            with self.lock:
                custom = read_override(self.path)
            if custom is not None:
                return custom
        except (OSError, ValueError):
            logger.warning("未能读取用户的 AI 指令，使用内置说明。")
        return default_instructions()

    def save(self, content):
        try:
            data = validate_instructions(content)
        except ValueError:
            raise HTTPException(422, "AI 指令必须是有效的 UTF-8 文本，不能为空，且不能超过 32 KiB。") from None
        with self.lock:
            temporary = None
            try:
                check_local_path(self.path.parent, directory=True)
                with NamedTemporaryFile(dir=self.path.parent, prefix=".agent-", suffix=".tmp", delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(data)
                temporary.replace(self.path)
                temporary = None
                return self._response()
            except (OSError, ValueError):
                raise HTTPException(409, "无法保存 AI 指令，请检查数据目录后重试。") from None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def reset(self):
        with self.lock:
            try:
                self.path.unlink(missing_ok=True)
                return self._response()
            except (OSError, ValueError):
                raise HTTPException(409, "无法恢复内置 AI 指令，请检查数据目录后重试。") from None
