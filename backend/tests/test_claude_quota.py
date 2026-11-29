from datetime import datetime, timezone
import json
from unittest.mock import patch
from zoneinfo import ZoneInfo

from backend.ai_usage import AiUsage
from backend.ai_log_usage import LogUsage
from backend.claude_quota import ClaudeQuota, write_status
from backend.config import AiUsageConfig


def test_statusline_selects_only_valid_quota_fields_and_preserves_api(tmp_path):
    path = tmp_path / "vitals-quota.json"
    usage = AiUsage(None, AiUsageConfig(), ZoneInfo("UTC"), LogUsage(tmp_path, tmp_path))
    usage.claude_quota = ClaudeQuota(path)
    data = {"private": "fixture-sensitive", "rate_limits": {
        "five_hour": {"used_percentage": 20.4, "resets_at": 2000, "private": "fixture-sensitive"},
        "seven_day": {"used_percentage": True, "resets_at": 5000},
        "unknown": {"secret": "fixture-sensitive"},
    }}
    now = datetime.fromtimestamp(1000, timezone.utc)
    with patch("backend.claude_quota.time.time", return_value=1000):
        write_status(data, path)
        result = usage.local_source("claude", "Claude Code", now.date(), now.date(), now)
    assert json.loads(path.read_bytes()) == {"five_hour": {"used_percentage": 20.4, "resets_at": 2000}}
    assert result["id"] == "claude"
    assert result["quota"] == {"five_hour": {"remaining_percent": 80, "resets_at": 2000}, "seven_day": None}
    with patch("backend.claude_quota.time.time", return_value=2000):
        assert usage.claude_quota.read() is None


def test_daily_failure_backoff_and_ten_minute_success_cache(tmp_path):
    path = tmp_path / "vitals-quota.json"
    reader = ClaudeQuota(path)
    with patch("backend.claude_quota.time.monotonic") as tick, patch("backend.claude_quota.time.time", return_value=100):
        tick.return_value = 10
        assert reader.read() is None
        path.write_text("{}", encoding="utf-8")
        tick.return_value += 86400
        assert reader.read() is None
        write_status({"rate_limits": {"seven_day": {"used_percentage": 99, "resets_at": 200}}}, path)
        tick.return_value += 86399
        assert reader.read() is None
        tick.return_value += 1
        assert reader.read()["seven_day"]["remaining_percent"] == 1
        path.write_text("{malformed", encoding="utf-8")
        tick.return_value += 599
        assert reader.read()["seven_day"]["remaining_percent"] == 1
        tick.return_value += 1
        assert reader.read() is None
