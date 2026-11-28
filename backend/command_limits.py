"""Admission limit for one Deck router or one device queue; called under its owner lock."""
from collections import deque

from fastapi import HTTPException


class BurstLimit:
    def __init__(self, capacity):
        self.capacity = capacity
        self.timestamps = deque()

    def take(self, now, count=1):
        while self.timestamps and now - self.timestamps[0] >= 1:
            self.timestamps.popleft()
        if len(self.timestamps) + count > self.capacity:
            raise HTTPException(429, "操作过于频繁，请稍后重试", headers={"Retry-After": "1"})
        self.timestamps.extend([now] * count)
