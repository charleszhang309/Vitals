"""Hub-only notifications. Keep request identities private and never queue a task payload."""

import asyncio
from collections import Counter, OrderedDict
from dataclasses import dataclass
import logging
import time

from .config import AiTaskPushConfig, WebhookConfig
from .monitor import Rules, send_webhook, utc_now


logger = logging.getLogger(__name__)
TOOLS = {"codex": "Codex", "claude_code": "Claude Code"}
STATES = {"needs_user": "需要你处理", "completed": "已完成", "error": "异常停止"}
LIMIT = 4096
WINDOW = 10
GRACE = 15


def eligible(task):
    state, detail = task["state"], task["detail"]
    if detail in ("quiet", "interrupted", "stale"):
        return False
    if state == "needs_user":
        return detail in ("approval", "question")
    if state == "completed" and not task.get("managed"):
        start, end = task["turn_started_at"], task["ended_at"]
        return start is not None and end is not None and end - start >= 120_000
    return state in ("completed", "error")


def safe_name(value):
    return value if value.isprintable() and "/" not in value and "\\" not in value else ""


@dataclass(frozen=True)
class Notice:
    at: float
    device: str
    generation: int
    state: str
    title: str
    body: str


def notification(batch):
    if len(batch) > 1:
        counts = Counter(item.state for item in batch)
        body = " · ".join(f"{label} {counts[state]}" for state, label in STATES.items() if counts[state])
        return Rules.event("ai_tasks", "AI 任务", body, utc_now())
    return Rules.event("ai_tasks", batch[0].title, batch[0].body, utc_now())


class AiTaskPush:
    def __init__(self, refresh, *, clock=time.monotonic, sender=send_webhook):
        self.refresh = refresh
        self.clock = clock
        self.sender = sender
        self.client = None
        self.webhook = WebhookConfig()
        self.config = AiTaskPushConfig()
        self.previous = {}
        self.boundaries = {}
        self.seen = OrderedDict()
        self.pending = {}
        self.timer = self.worker = None

    @property
    def enabled(self):
        return self.config.enabled and self.webhook.kind != "disabled" and self.client is not None

    def reset(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.worker:
            self.worker.cancel()
            self.worker = None
        self.pending.clear()
        self.previous.clear()
        self.boundaries.clear()

    def configure(self, config, webhook):
        self.config, self.webhook = config, webhook
        if not self.enabled:
            self.reset()

    def observe(self, tasks, generations, requests, now_ms, tools):
        """Compare successive live snapshots, including changes to the oldest managed request."""
        if not self.enabled:
            return
        # A collector can need several polls to read its initial transcripts.
        # Keep a separate wall-clock cutoff for each online generation and tool.
        boundaries = {(device, generation, tool): self.boundaries.get((device, generation, tool), now_ms)
                      for device, generation in generations.items() for tool in tools}
        current = {}
        for task in tasks:
            tid, device, state = task["id"], task["device_id"], task["state"]
            managed = bool(task.get("managed"))
            generation = -1 if managed else generations.get(device)
            if generation is None:
                continue
            key = (tid, task["turn_started_at"], requests.get(tid) if managed else None, state)
            source = (generation, managed)
            current[tid] = source, key
            old = self.previous.get(tid)
            if old == current[tid] or not eligible(task):
                continue
            # Remember even silent baselines and suppressed transitions to prevent replays.
            if key in self.seen:
                self.seen.move_to_end(key)
                continue
            self.seen[key] = None
            if len(self.seen) > LIMIT:
                self.seen.popitem(last=False)
            stream = device, generation, task["tool"]
            event_at = task["ended_at"] if task["ended_at"] is not None else task["last_activity_at"]
            baseline = not old and (managed or stream not in self.boundaries or task.get("client") == "vitals")
            if not managed and event_at < boundaries[stream]:
                continue
            if baseline or (old and old[0] != source) or not getattr(self.config, state):
                continue
            title = f"{TOOLS[task['tool']]} {STATES[state]}"
            body = " · ".join(filter(None, (safe_name(task["project"]), safe_name(task["device_name"]))))
            if len(self.pending) < LIMIT:
                self.pending[key] = Notice(self.clock(), device, generation, state, title, body)
        self.previous = current
        self.boundaries = boundaries
        for key, item in list(self.pending.items()):
            if not self.valid(key, item):
                del self.pending[key]
        if not self.pending and self.timer:
            self.timer.cancel()
            self.timer = None
        self.schedule()

    def valid(self, key, item):
        row = self.previous.get(key[0])
        return (self.enabled and getattr(self.config, item.state) and row and row[0][0] == item.generation
                and (item.state != "needs_user" or row[1] == key) and self.pending.get(key) is item)

    def next_batch(self):
        # A single notification must wait for the burst window too. For a summary,
        # wait until every included request has had its full grace period.
        start = next(iter(self.pending.values())).at
        batch = {k: v for k, v in self.pending.items() if v.at <= start + WINDOW}
        deadlines = {key: item.at + GRACE if item.state == "needs_user" else start + WINDOW
                     for key, item in batch.items()}
        if len(batch) > 3:
            return max(deadlines.values()), batch
        due = min(deadlines.values())
        return due, {key: item for key, item in batch.items() if deadlines[key] == due}

    def schedule(self):
        if not self.pending or self.timer or self.worker:
            return
        due, _ = self.next_batch()
        self.timer = asyncio.get_running_loop().call_later(max(0, due - self.clock()), self.flush)

    def flush(self):
        self.timer = None
        self.worker = asyncio.create_task(self.deliver())

    async def deliver(self):
        try:
            # Recheck offline/expiry even when no metrics client has driven a recent snapshot.
            self.refresh()
            if not self.pending:
                return
            due, batch = self.next_batch()
            if due > self.clock():
                return
            groups = [batch] if len(batch) > 3 else [{k: v} for k, v in batch.items()]
            for group in groups:
                for _ in range(2):
                    self.refresh()
                    live = [item for key, item in group.items() if self.valid(key, item)]
                    if not live:
                        break
                    event = notification(live)
                    config = self.webhook
                    try:
                        async with asyncio.timeout(config.timeout_seconds):
                            await self.sender(self.client, config, event)
                        break
                    except Exception as error:
                        logger.warning("AI 任务推送失败（%s）", type(error).__name__)
                for key, item in group.items():
                    if self.pending.get(key) is item:
                        del self.pending[key]
        except Exception as error:
            self.pending.clear()
            logger.warning("AI 任务推送处理失败（%s）", type(error).__name__)
        finally:
            if self.worker is asyncio.current_task():
                self.worker = None
                self.schedule()
