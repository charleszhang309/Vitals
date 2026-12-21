import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from backend import ai_task_push, agents
from backend.ai_task_push import AiTaskPush
from backend.config import AiTaskPushConfig, WebhookConfig
from backend.tests.hostauth import pair_client
from backend.tests.test_ai_tasks_hub import NOW, SETUP, STATUS, beat, enroll, hub, task, worker_modules


ON = AiTaskPushConfig(enabled=True)
CHANNEL = WebhookConfig(kind="bark", bark_url_template="https://example.test/secret/{title}/{body}")


class Clock:
    def __init__(self):
        self.now = 0
        self.send = AsyncMock()
        self.push = AiTaskPush(Mock(), clock=lambda: self.now, sender=self.send)
        self.push.client = object()
        self.push.configure(ON, CHANNEL)

    def show(self, *tasks, request=None, generation=1, now_ms=NOW, tools=("codex", "claude_code")):
        self.push.observe(tasks, {"claimed": generation}, {row["id"]: request for row in tasks}, now_ms, tools)

    async def advance(self, seconds):
        self.now += seconds
        # Wake the actual callback against virtual time, including early wakes.
        if self.push.timer:
            self.push.timer.cancel()
            self.push.flush()
            await self.push.worker

    @property
    def events(self):
        return [call.args[2] for call in self.send.await_args_list]


def test_grace_replacement_dedupe_and_allow_list():
    async def scenario():
        c = Clock()
        running = task("id-secret", managed=True, title="secret", prompt="secret", command="secret",
                       question="secret", error="secret", path="secret", device_name="ASUS")
        waiting = dict(running, state="needs_user", detail="approval")
        c.show(running)
        c.show(waiting, request="req-secret-a")
        await c.advance(14.99)
        assert not c.events
        c.show(running)
        assert c.push.timer is None
        c.show(waiting, request="req-secret-b")
        await c.advance(10)
        c.show(waiting, request="req-secret-c")
        await c.advance(5)
        assert not c.events
        c.show(dict(waiting, revision=11), request="req-secret-c")
        await c.advance(10)
        event, = c.events
        assert event == {"type": "ai_tasks", "title": "Codex 需要你处理", "message": "Vitals · ASUS",
                         "timestamp": event["timestamp"]}
        assert "secret" not in repr(event)
        c.show(running)
        c.show(waiting, request="req-secret-c")
        await c.advance(600)
        assert len(c.events) == 1
        c.show(dict(waiting, detail="question"), request="req-secret-d")
        await c.advance(15)
        assert len(c.events) == 2
        c.show(dict(running, state="completed", ended_at=NOW + 1))
        await c.advance(10)
        assert c.events[-1]["title"] == "Codex 已完成"
        c.show(dict(running, managed=False, client="vitals", turn_started_at=NOW - 130000,
                    state="completed", ended_at=NOW))
        assert not c.push.timer

    asyncio.run(scenario())


@pytest.mark.parametrize("tool", ["codex", "claude_code"])
def test_collection_turns_baselines_and_exclusions(tool):
    async def scenario():
        c = Clock()
        running = task("one", tool=tool)
        question = dict(running, state="needs_user", detail="question")
        c.show(question)
        c.show(running)
        c.show(question)
        assert not c.push.timer
        for detail in ("quiet", "interrupted", "stale"):
            c.show(running)
            c.show(dict(running, state="needs_user" if detail == "quiet" else "error", detail=detail))
            assert not c.push.timer
        for duration in (119999, 120000):
            running = dict(running, turn_started_at=NOW + duration)
            c.show(running)
            c.show(dict(running, state="completed", ended_at=NOW + 2 * duration))
            await c.advance(10)
        assert len(c.events) == 1
        label = "Claude Code" if tool == "claude_code" else "Codex"
        assert c.events[0]["title"] == label + " 已完成"
        c.show(dict(question, turn_started_at=NOW + 222222))
        await c.advance(15)
        c.show(dict(question, turn_started_at=NOW + 222222, detail="approval"))
        await c.advance(120)
        assert len(c.events) == 2 and c.events[1]["title"] == label + " 需要你处理"
        c.show(dict(running, state="error", detail="failed", device_name=r"C:\private", project="/private"))
        await c.advance(10)
        assert c.events[-1]["title"] == label + " 异常停止" and c.events[-1]["message"] == ""
        c.show(running)
        c.show(dict(running, state="error", detail="failed"))
        assert c.push.timer is None

    asyncio.run(scenario())


def test_offline_reconnect_retention_and_collection_reenable():
    async def scenario():
        c = Clock()
        running = task("one")
        waiting = dict(running, state="needs_user", detail="approval")
        error = dict(running, state="error", detail="failed")
        c.show(running)
        c.show(waiting)
        c.show(waiting, generation=None)
        await c.advance(30)
        c.show(error, generation=2)
        c.show(running, generation=2)
        c.show(dict(waiting, turn_started_at=NOW + 1), generation=3)
        assert not c.push.timer
        c.show(running)
        c.show(dict(error, turn_started_at=NOW + 2))
        assert c.push.timer
        c.show(generation=None)
        c.show(dict(waiting, turn_started_at=NOW + 3))
        await c.advance(30)
        assert not c.events

    asyncio.run(scenario())


def test_ten_second_bursts_and_bounded_history(monkeypatch):
    async def scenario():
        c = Clock()
        rows = [task(str(i)) for i in range(4)]
        c.show(*rows)
        for i in range(4):
            rows[i] = dict(rows[i], state="error" if i < 2 else "completed", ended_at=NOW + 120000)
            c.show(*rows)
            await c.advance(3 if i < 3 else 1)
        assert [(e["title"], e["message"]) for e in c.events] == [("AI 任务", "已完成 2 · 异常停止 2")]
        c.show(*(task(str(i), activity=NOW + 1) for i in range(3)))
        c.show(*(dict(row, turn_started_at=NOW + 1, ended_at=NOW + 120001) for row in rows[:3]))
        await c.advance(10)
        assert len(c.events) == 4
        monkeypatch.setattr(ai_task_push, "LIMIT", 8)
        for i in range(100):
            c.show(task("x", "error", NOW + i))
        assert len(c.push.seen) <= 8 and len(c.push.pending) <= 8
        c.push.reset()

    asyncio.run(scenario())


def test_disabled_and_live_changes():
    async def scenario():
        c = Clock()
        running = task("one")
        error = dict(running, state="error")
        for config, webhook in [(AiTaskPushConfig(), CHANNEL), (ON, WebhookConfig()),
                                (AiTaskPushConfig(enabled=True, error=False, completed=False, needs_user=False), CHANNEL)]:
            c.push.configure(config, webhook)
            c.show(running)
            c.show(dict(running, state="needs_user", detail="approval"))
            c.show(dict(running, state="completed", ended_at=NOW + 120000))
            c.show(error)
            assert not c.push.timer and not c.push.worker and not c.push.pending
        c.push.configure(ON, CHANNEL)
        c.show(error)
        assert not c.push.timer
        c.show(running)
        c.show(dict(error, turn_started_at=NOW + 1))
        assert c.push.timer
        c.push.configure(ON, WebhookConfig())
        assert not c.push.timer and not c.push.worker
        c.push.configure(ON, CHANNEL)
        c.show(dict(error, turn_started_at=NOW + 2))
        assert not c.push.timer
        c.show(running)
        c.show(dict(error, turn_started_at=NOW + 3))
        new = WebhookConfig(kind="json", json_url="https://example.test/new")
        c.push.configure(ON, new)
        await c.advance(10)
        assert c.send.await_count == 1 and c.send.await_args.args[1] is new

    asyncio.run(scenario())


def test_timeout_and_redacted_retry(caplog):
    async def scenario():
        c = Clock()
        c.push.configure(ON, CHANNEL.model_copy(update={"timeout_seconds": .01}))

        async def blocked(*args):
            if c.send.await_count == 1:
                await asyncio.Event().wait()
            raise ValueError("https://secret/secret Vitals")

        c.send.side_effect = blocked
        c.show(task("one"))
        c.show(task("one", "error"))
        assert not c.send.called
        await c.advance(10)
        assert c.send.await_count == 2 and not c.push.timer and not c.push.worker
        assert "TimeoutError" in caplog.text and "ValueError" in caplog.text
        assert "secret" not in caplog.text and "Vitals" not in caplog.text

    asyncio.run(scenario())


def test_host_setup_live_agent_reconnect_and_silent_activation(hub):
    app, client = hub.create(ai_tasks={"enabled": True})
    with client:
        pair_client(app, client)
        push = app.state.monitor.ai_tasks.push
        push.sender = AsyncMock()
        headers = enroll(client, "phone")
        running = task("one", tool="claude_code")
        waiting = dict(running, state="needs_user", detail="approval")
        beat(client, "phone", headers, rows=[waiting])
        assert client.patch(SETUP, json={"ai_tasks": {"push": {"enabled": True, "completed": False}}}).status_code == 200
        assert not push.enabled and not push.timer
        assert client.patch(SETUP, json={"webhook": {"kind": "bark", "device_key": "fixture"}}).status_code == 200
        assert push.enabled and not push.timer
        saved = client.patch(SETUP, json={"ai_tasks": {"push": {"needs_user": False}}}).json()
        assert saved["ai_tasks"]["push"] == dict(enabled=True, completed=False, needs_user=False, error=True)
        assert "push" not in client.get(STATUS).json()
        reply = beat(client, "phone", headers, rows=[running], seq=2).json()
        assert "push" not in reply["ai_tasks_config"]
        hub.clock.monotonic += agents.OFFLINE_AFTER + 1
        beat(client, "phone", headers, rows=[dict(running, state="error")], seq=3)
        assert not push.timer
        beat(client, "phone", headers, rows=[running], seq=4)
        beat(client, "phone", headers, rows=[dict(running, state="error", turn_started_at=NOW + 1)], seq=5)
        assert push.timer
        assert client.patch(SETUP, json={"webhook": {"kind": "disabled"}}).status_code == 200
        assert not push.timer and not push.worker
        push.sender.assert_not_called()


def test_deferred_history_and_new_tool_do_not_replay_notifications():
    async def scenario():
        c = Clock()
        c.show(tools=("codex",))
        failed = task("old", "error", NOW - 1000, detail="failed")
        completed = task("long", "completed", NOW - 240000, ended=NOW - 1)
        c.show(failed, completed, now_ms=NOW + 5000)
        deferred = task("later", "error", NOW + 2000, tool="claude_code", detail="failed")
        c.show(deferred, now_ms=NOW + 10000)
        assert not c.push.pending
        c.show(task("fresh", "completed", NOW - 240000, ended=NOW + 1),
               task("new", "error", NOW + 6000, tool="claude_code"), now_ms=NOW + 11000)
        assert len(c.push.pending) == 2
        c.show(generation=2, now_ms=NOW + 12000)
        c.show(task("previous", "error", NOW + 11000), generation=2, now_ms=NOW + 13000)
        assert not c.push.pending

    asyncio.run(scenario())


def test_new_tasks_after_empty_sync_and_revalidation_during_delivery():
    async def scenario():
        c = Clock()
        c.show()
        rows = [task(str(i), "needs_user", detail="approval") for i in range(2)]
        c.show(*rows)
        assert len(c.push.pending) == 2

        async def slow(*args):
            c.show(*(dict(row, state="running", detail=None) for row in rows))
            raise OSError

        c.send.side_effect = slow
        await c.advance(15)
        assert c.send.await_count == 1 and not c.push.pending
        c.show(task("new", "error"))

        async def disable(*args):
            c.push.configure(ON.model_copy(update={"error": False}), CHANNEL)
            raise OSError

        c.send.side_effect = disable
        await c.advance(10)
        assert c.send.await_count == 2 and not c.push.pending

    asyncio.run(scenario())
