"""One delivery cooldown for all host notification test routes."""

import asyncio
from time import monotonic

import httpx

from .monitor import Rules, send_webhook, utc_now


class NotificationTest:
    def __init__(self):
        self.next_at = float("-inf")

    def rate_limited(self):
        return monotonic() < self.next_at

    async def deliver(self, request, config):
        now = monotonic()
        if now < self.next_at:
            return {"ok": False, "code": "rate_limited"}
        if config.kind == "disabled":
            return {"ok": False, "code": "disabled"}
        self.next_at = now + 10
        event = Rules.event("test", "Vitals 推送测试", "收到这条消息，说明 Vitals 通知已接通。", utc_now())
        try:
            await asyncio.wait_for(
                send_webhook(request.app.state.external_client, config, event), config.timeout_seconds,
            )
        except (TimeoutError, httpx.TimeoutException):
            return {"ok": False, "code": "timeout"}
        except Exception:
            return {"ok": False, "code": "delivery_failed"}
        return {"ok": True, "code": None}
