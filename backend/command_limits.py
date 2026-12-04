"""Rolling admission limit; called under its owner's lock."""
from collections import deque

from fastapi import HTTPException


class BurstLimit:
    def __init__(self, capacity, *, window_seconds=1):
        self.capacity = capacity
        self.window_seconds = window_seconds
        self.timestamps = deque()

    def take(self, now, count=1):
        while self.timestamps and now - self.timestamps[0] >= self.window_seconds:
            self.timestamps.popleft()
        if len(self.timestamps) + count > self.capacity:
            raise HTTPException(429, "操作过于频繁，请稍后重试", headers={"Retry-After": str(self.window_seconds)})
        self.timestamps.extend([now] * count)
