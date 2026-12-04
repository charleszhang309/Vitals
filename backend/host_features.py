"""Host-side hardware discovery, separate from the high frequency metrics sampler."""

import asyncio
import logging
from datetime import datetime, timezone
from time import monotonic

from mac_agent import keyboard_policy, screenshot
from . import deck_windows

logger = logging.getLogger(__name__)


def native_state(platform):
    if platform == "windows":
        from .native_control import windows_state
        return windows_state()
    if platform == "macos":
        from mac_agent.native_mac import state
        return state()
    return {}


def control_capabilities(platform):
    if platform == "windows":
        from .native_control import windows_capabilities
        return windows_capabilities()
    if platform == "macos":
        from mac_agent.native_mac import capabilities
        return capabilities()
    return []


class HostFeatures:
    def __init__(self, identity, inventory):
        self.identity = identity
        self.inventory = inventory
        self.labels = []
        self.checked_at = None
        self.valid_until = 0
        self.lock = asyncio.Lock()

    async def refresh(self):
        async with self.lock:
            if monotonic() >= self.valid_until:
                probes = await asyncio.gather(
                    self.inventory.capabilities(),
                    asyncio.to_thread(control_capabilities, self.identity["platform"]),
                    return_exceptions=True,
                )
                supported = set()
                for result in probes:
                    if isinstance(result, Exception):
                        logger.info("主机能力探测暂不可用 (%s)", type(result).__name__)
                    else:
                        supported.update(result)
                self.labels = sorted(supported)
                self.checked_at = datetime.now(timezone.utc).isoformat()
                self.valid_until = monotonic() + 600
            return self.labels

    async def run(self):
        while True:
            await self.refresh()
            await asyncio.sleep(max(1, self.valid_until - monotonic()))

    async def info(self):
        platform = self.identity["platform"]
        labels, state = await asyncio.gather(
            self.refresh(), asyncio.to_thread(native_state, platform), return_exceptions=True
        )
        capabilities = set(labels) if isinstance(labels, list) else set()
        capabilities.discard("clipboard")
        if platform == "macos" or (platform == "windows" and await asyncio.to_thread(deck_windows.interactive_clipboard_available)):
            capabilities.add("clipboard")
        if platform == "windows":
            # Battery reports refresh more often than the other hardware probes.
            if self.inventory.has_peripherals():
                capabilities.add("peripherals")
            else:
                capabilities.discard("peripherals")
        data = {**self.identity, "capabilities": sorted(capabilities), "dnd": None}
        if isinstance(state, dict):
            if state.get("appearance") in ("light", "dark"):
                data["appearance"] = state["appearance"]
            if isinstance(state.get("dnd"), bool):
                data["dnd"] = state["dnd"]
        if platform == "macos":
            keyboard, screen = await asyncio.gather(asyncio.to_thread(keyboard_policy.status),
                                                     asyncio.to_thread(screenshot.screen_recording_allowed),
                                                     return_exceptions=True)
            data["permissions"] = {**(keyboard if isinstance(keyboard, dict) else {}),
                                   "screen_recording": screen if isinstance(screen, bool) else None}
        return data
