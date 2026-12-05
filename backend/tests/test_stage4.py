"""验证本地文档预览、聊天配置与流式历史。"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
import pytest

from backend.tests.hostauth import HOST_DENIAL, pair_client
from backend.ai import ChatHistory
from backend.config import HealthConfig, Settings
from backend.health import HealthStore
from backend.main import create_app
from backend.scratchpad import PREVIEW_LIMIT, Scratchpad


def local_client(app, *, host=False):
    url = "http://127.0.0.1" if host else "http://localhost"
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=url)
    return pair_client(app, client) if host else client


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_pdf_is_inline_only_when_requested_and_valid(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Scratchpad(root).initialize()
            app = create_app(Settings(), root)
            async with local_client(app) as client:
                async def upload(name, value):
                    response = await client.post("/api/scratchpad/file", files={"file": (name, value, "application/pdf")})
                    self.assertEqual(response.status_code, 201)
                    return f"/api/scratchpad/files/{response.json()['id']}"

                data = b"%PDF-1.7\nfixture"
                pdf = await upload("报告.pdf", data)
                opened = await client.get(pdf + "?preview=true")
                self.assertEqual(opened.status_code, 200)
                self.assertEqual(opened.content, data)
                self.assertEqual(opened.headers["content-type"], "application/pdf")
                self.assertEqual(opened.headers["x-content-type-options"], "nosniff")
                self.assertTrue(opened.headers["content-disposition"].startswith("inline;"))
                for suffix in ("", "?preview=true&download=true"):
                    response = await client.get(pdf + suffix)
                    self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
                fake = await upload("fake.pdf", b"<html>arbitrary upload</html>")
                response = await client.get(fake + "?preview=true")
                self.assertEqual(response.headers["content-type"], "application/octet-stream")
                self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
                large = await upload("large.pdf", data + b"0" * (PREVIEW_LIMIT - len(data) + 1))
                response = await client.get(large + "?preview=true")
                self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_settings_persist_only_the_two_public_flags(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "config.json"
            initial = {"port": 4123, "ai": {"api_key": "private-key", "base_url": "https://api.openai.com/v1",
                                            "model": "gpt-6-luna", "enabled": False}}
            path.write_text(json.dumps(initial), encoding="utf-8")
            app = create_app(data_dir=root, config_path=path)
            async with local_client(app, host=True) as client:
                before = await client.get("/api/ai/settings")
                self.assertEqual(before.json(), {"enabled": False, "include_vitals_context": True, "configured": True})
                result = await client.patch("/api/ai/settings", json={"enabled": True, "include_vitals_context": False})
                self.assertEqual(result.json(), {"enabled": True, "include_vitals_context": False, "configured": True})
                self.assertEqual((await client.get("/api/ai/status")).json(), {"enabled": True})
                for update in ({"api_key": "replace"}, {"base_url": "https://example.org"}, {"enabled": "true"}):
                    self.assertEqual((await client.patch("/api/ai/settings", json=update)).status_code, 422)
            fresh = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(fresh, {**initial, "ai": {**initial["ai"], "enabled": True, "include_vitals_context": False}})

    async def test_chat_stream_persists_and_syncs_and_can_be_cleared(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = Scratchpad(root)
            store.initialize()
            store.add_text("synthetic scratchpad item")
            app = create_app(Settings(ai={"enabled": True, "api_key": "test-key", "include_vitals_context": False}), root)
            calls = []

            def provider(request):
                self.assertEqual(str(request.url), "https://api.openai.com/v1/chat/completions")
                self.assertEqual(request.headers["authorization"], "Bearer test-key")
                calls.append(json.loads(request.content))
                chunks = ['data: {"choices":[{"delta":{"content":"你好"}}]}',
                          'data: {"choices":[{"delta":{"content":"，测试成功。"}}]}', "data: [DONE]"]
                return httpx.Response(200, content=("\n\n".join(chunks) + "\n\n").encode())

            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as external, local_client(app) as client:
                app.state.external_client = external
                response = await client.post("/api/ai/chat", json={"message": "  hello  "})
                self.assertEqual(response.status_code, 200)
                self.assertIn("text/event-stream", response.headers["content-type"])
                self.assertIn("event: delta", response.text)
                self.assertIn("event: done", response.text)
                self.assertEqual(calls[0]["model"], "gpt-6-luna")
                self.assertTrue(calls[0]["stream"])
                self.assertIn("max_completion_tokens", calls[0])
                self.assertEqual(calls[0]["reasoning_effort"], "none")
                self.assertNotIn("scratchpad", calls[0]["messages"][0]["content"])
                self.assertEqual(calls[0]["messages"][-1]["content"], "hello")
                await client.post("/api/ai/chat", json={"message": "整理中转站最新内容"})
                self.assertIn("synthetic scratchpad item", calls[1]["messages"][-2]["content"])
                self.assertEqual(calls[1]["messages"][-2]["role"], "user")
                self.assertEqual(calls[1]["messages"][1]["content"], "hello")
                async with local_client(app) as other:
                    items = (await other.get("/api/ai/messages")).json()
                    self.assertEqual([item["role"] for item in items], ["user", "assistant"] * 2)
                    self.assertEqual(items[1]["content"], "你好，测试成功。")
                    self.assertEqual((await other.delete("/api/ai/messages")).status_code, 204)
                self.assertEqual((await client.get("/api/ai/messages")).json(), [])

    async def test_scratchpad_context_requires_a_request_for_records(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = Scratchpad(root)
            store.initialize()
            for index in range(6):
                store.add_text(f"private record {index}")
            app = create_app(Settings(ai={"enabled": True, "api_key": "test-key", "include_vitals_context": False}), root)
            calls = []

            def provider(request):
                calls.append(json.loads(request.content)["messages"])
                return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as external, local_client(app) as client:
                app.state.external_client = external
                for prompt in ("帮我看看中转站刚存的东西", "请总结一下中转站里最近的记录！", "中转站最新内容，帮我整理一下"):
                    with self.subTest(prompt=prompt):
                        await client.post("/api/ai/chat", json={"message": prompt})
                        record_text = calls[-1][-2]["content"]
                        self.assertIn("private record 5", record_text)
                        self.assertNotIn("private record 0", record_text)
                for prompt in ("中转站怎么用？", "不要帮我查看中转站的内容", "‘整理中转站最新内容’会发送什么？"):
                    with self.subTest(prompt=prompt):
                        await client.post("/api/ai/chat", json={"message": prompt})
                        self.assertFalse(any("private record" in item["content"] for item in calls[-1]))

    async def test_persona_reloads_in_both_routes_with_an_alternative_official_model(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            agent_file = root / "agent.md"
            store = Scratchpad(root)
            store.initialize()
            note = store.add_text("Synthetic note")
            settings = Settings(ai={"enabled": True, "api_key": "test-key", "include_vitals_context": False,
                                    "model": " gpt-6-sol "})
            self.assertTrue(settings.ai.configured)
            app = create_app(settings, root)
            calls = []

            def provider(request):
                self.assertEqual(request.url.host, "api.openai.com")
                payload = json.loads(request.content)
                self.assertEqual(payload["model"], "gpt-6-sol")
                self.assertNotIn("reasoning_effort", payload)
                calls.append(payload["messages"][0]["content"])
                if payload["stream"]:
                    return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

            with patch("backend.ai_instructions.AGENT_PATH", agent_file):
                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as external, local_client(app) as client:
                    app.state.external_client = external
                    agent_file.write_text("Persona v1", encoding="utf-8")
                    await client.post("/api/ai/chat", json={"message": "Hello"})
                    self.assertIn("Persona v1", calls[-1])
                    agent_file.write_text("Persona v2", encoding="utf-8")
                    await client.post("/api/ai/chat", json={"message": "Hello again"})
                    self.assertIn("Persona v2", calls[-1])
                    agent_file.write_text("Persona v3", encoding="utf-8")
                    response = await client.post("/api/ai/analyze", json={"id": note["id"]})
                    self.assertEqual(response.json(), {"result": "ok"})
                    self.assertIn("Persona v3", calls[-1])
                    agent_file.unlink()
                    await client.post("/api/ai/analyze", json={"id": note["id"]})
                    self.assertNotIn("Persona v3", calls[-1])
            self.assertFalse(settings.ai.model_copy(update={"base_url": Settings(ai={"base_url": "https://example.com/v1"}).ai.base_url}).configured)

    async def test_instructions_round_trip_and_next_chat_prompt(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Scratchpad(root).initialize()
            default_file = root / "bundled-agent.md"
            default = "内置指令\n"
            default_file.write_bytes(default.encode("utf-8"))
            settings = Settings(ai={"enabled": True, "api_key": "test-key", "include_vitals_context": False})
            app = create_app(settings, root)
            prompts = []

            def provider(request):
                prompts.append(json.loads(request.content)["messages"][0]["content"])
                return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

            route = "/api/ai/instructions"
            defaults = {"content": default, "customized": False, "default_content": default, "max_bytes": 32 * 1024}
            with patch("backend.ai_instructions.AGENT_PATH", default_file):
                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as external, local_client(app, host=True) as client:
                    app.state.external_client = external
                    self.assertEqual((await client.get(route)).json(), defaults)
                    await client.post("/api/ai/chat", json={"message": "Hello"})
                    self.assertIn(default.strip(), prompts[-1])
                    custom = "自定义指令\r\n"
                    cross_site = {"Origin": "https://elsewhere.test", "Sec-Fetch-Site": "cross-site"}
                    denied = await client.put(route, json={"content": custom}, headers=cross_site)
                    self.assertEqual((denied.status_code, denied.json()), (403, HOST_DENIAL))
                    saved = {**defaults, "content": custom, "customized": True}
                    self.assertEqual((await client.put(route, json={"content": custom})).json(), saved)
                    self.assertEqual((await client.get(route)).json(), saved)
                    await client.post("/api/ai/chat", json={"message": "Hello again"})
                    self.assertIn(custom.strip(), prompts[-1])
                    self.assertNotIn(default.strip(), prompts[-1])
                    self.assertEqual((await client.delete(route)).json(), defaults)
                    self.assertEqual((await client.get(route)).json(), defaults)
                    await client.post("/api/ai/chat", json={"message": "Hello once more"})
                    self.assertIn(default.strip(), prompts[-1])
                    self.assertNotIn(custom.strip(), prompts[-1])

    async def test_instructions_validate_utf8_size_and_nonblank_content(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Scratchpad(root).initialize()
            app = create_app(Settings(), root)
            route = "/api/ai/instructions"
            async with local_client(app, host=True) as client:
                max_bytes = (await client.get(route)).json()["max_bytes"]
                limit = "睡" * (max_bytes // 3) + "a" * (max_bytes % 3)
                saved = await client.put(route, json={"content": limit})
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.json()["content"], limit)
                for value in ("", "\n \t\u3000", limit + "睡"):
                    with self.subTest(length=len(value)):
                        self.assertEqual((await client.put(route, json={"content": value})).status_code, 422)
                self.assertEqual((await client.get(route)).json(), saved.json())

    async def test_provider_error_and_missing_credentials_do_not_create_history(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Scratchpad(root).initialize()
            settings = Settings(ai={"enabled": True, "api_key": "test-key", "include_vitals_context": False})
            app = create_app(settings, root)
            async with local_client(app, host=True) as client, httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(429, text="secret test-key")),
            ) as external:
                app.state.external_client = external
                result = await client.post("/api/ai/chat", json={"message": "hello"})
                self.assertIn("event: error", result.text)
                self.assertNotIn("test-key", result.text)
                self.assertEqual((await client.get("/api/ai/messages")).json(), [])
                await client.patch("/api/ai/settings", json={"enabled": False})
                self.assertEqual((await client.post("/api/ai/chat", json={"message": "hello"})).status_code, 503)
            legacy = Settings(ai={"enabled": True, "api_key": "legacy", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"})
            async with local_client(create_app(legacy, root)) as client:
                self.assertFalse((await client.get("/api/ai/settings")).json()["configured"])
                self.assertEqual((await client.post("/api/ai/chat", json={"message": "hello"})).status_code, 503)

    async def test_context_is_narrow_and_history_keeps_the_latest_50(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = Scratchpad(root)
            store.initialize()
            health = HealthStore(store.connect, HealthConfig(timezone="America/Toronto"))
            health.initialize()
            health.ingest({"data": {"metrics": [{"name": "sleep_analysis", "units": "hr", "data": [{
                "date": "2026-11-24T12:00:00Z", "sleepStart": "2026-11-24T03:00:00Z",
                "sleepEnd": "2026-11-24T12:00:00Z", "totalSleep": 7,
            }]}]}}, 2)
            history = ChatHistory(store)
            for index in range(28):
                history.save(f"q{index}", f"a{index}")
            self.assertEqual(len(history.messages()), 50)
            self.assertEqual(history.messages()[0]["content"], "q3")
            app = create_app(Settings(ai={"enabled": True, "api_key": "test-key"},
                                      health={"timezone": "America/Toronto"}), root)
            app.state.monitor = SimpleNamespace(latest={"cpu": {"usage_percent": 42, "temperature_c": 51},
                "network": {"interfaces": [{"addresses": ["secret-address"]}]}, "gpus": [], "memory": {"percent": 60}})

            def provider(request):
                if request.url.host != "api.openai.com":
                    return httpx.Response(503)
                messages = json.loads(request.content)["messages"]
                snapshot = messages[-2]
                self.assertEqual(snapshot["role"], "user")
                self.assertIn('"cpu_percent": 42', snapshot["content"])
                self.assertNotIn("secret-address", snapshot["content"])
                context = json.loads(snapshot["content"].split("\n", 1)[1])
                self.assertEqual(context["today_date"], "2026-11-25")
                self.assertEqual(context["health"]["date"], "2026-11-25")
                self.assertEqual(context["health"]["sleep_status"], "pending_sync")
                for field in ("sleep_start", "sleep_end", "sleep_minutes"):
                    self.assertIsNone(context["health"][field])
                self.assertNotIn("stages", context["health"])
                self.assertEqual(len(messages), 15)
                return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as external, local_client(app) as client:
                app.state.external_client = external
                with patch("backend.ai.datetime", wraps=datetime) as clock, patch("backend.health.datetime", clock):
                    clock.now.return_value = datetime(2026, 11, 26, 2, tzinfo=timezone.utc)
                    reply = await client.post("/api/ai/chat", json={"message": "context"})
                self.assertIn("event: done", reply.text)


def test_sleep_hourly_uses_observed_segments_without_double_counting(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig())
    health.initialize()
    health.ingest({"data": {"metrics": [{"name": "sleep_analysis", "data": [
        {"start": "2026-01-03T00:30:00-05:00", "end": "2026-01-03T02:15:00-05:00", "value": "Core"},
        {"start": "2026-01-03T00:45:00-05:00", "end": "2026-01-03T01:15:00-05:00", "value": "Awake"},
    ]}]}}, 2)
    sleep = health.detail("sleep", datetime(2026, 1, 3, 17, tzinfo=timezone.utc))
    assert [hour["sleep_minutes"] for hour in sleep["hourly"]] == [15, 45, 15]


def sleep_export(*entries):
    return {"data": {"metrics": [{"name": "sleep_analysis", "units": "min", "data": list(entries)}]}}


def sleep_export_part(start, end, minutes):
    return {"date": "2026-01-03 00:00:00 -0500", "sleepStart": start, "sleepEnd": end,
            "totalSleep": minutes, "core": minutes}


@pytest.mark.parametrize("split_push", [False, True])
def test_same_date_sleep_fragments_survive_import_and_count_only_measured_minutes(tmp_path, split_push):
    store = Scratchpad(tmp_path)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig())
    health.initialize()
    early = sleep_export_part("2026-01-03 02:00:00 -0500", "2026-01-03 04:30:00 -0500", 135)
    late = sleep_export_part("2026-01-03 05:00:00 -0500", "2026-01-03 08:30:00 -0500", 200)
    pushes = [sleep_export(early), sleep_export(late)] if split_push else [sleep_export(early, late)]
    assert sum(health.ingest(document, 2) for document in pushes) == 2
    assert health.ingest(sleep_export(late), 2) == 0
    now = datetime(2026, 1, 3, 16, tzinfo=timezone.utc)
    detail = health.detail("sleep", now)
    sleep = detail["sleep"]
    assert sleep["start"] == "2026-01-03T07:00:00.000000+00:00"
    assert sleep["end"] == "2026-01-03T13:30:00.000000+00:00"
    assert sleep["total_minutes"] == 335
    assert sleep["in_bed_minutes"] == 360
    assert detail["hourly"] == []
    assert detail["weekly"][-1]["total_minutes"] == 335
    assert health.summary(now)["sleep"]["total_minutes"] == 335
    assert health.last_night_minutes(now) == 335


def test_sleep_overlap_does_not_double_count_legacy_summaries_or_merge_separate_naps(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig())
    health.initialize()
    morning = sleep_export_part("2026-01-03 02:00:00 -0500", "2026-01-03 08:30:00 -0500", 370)
    partial = sleep_export_part("2026-01-03 05:00:00 -0500", "2026-01-03 08:30:00 -0500", 200)
    nap = sleep_export_part("2026-01-03 14:00:00 -0500", "2026-01-03 14:30:00 -0500", 30)
    health.ingest(sleep_export(partial), 2)
    with store.connect() as db:
        # 模拟升级前以本地零点作为键的记录。
        db.execute("UPDATE health_samples SET at = ? WHERE metric = 'sleep_analysis'",
                   ("2026-01-03T05:00:00.000000+00:00",))
    health.ingest(sleep_export(morning), 2)
    now = datetime(2026, 1, 3, 16, tzinfo=timezone.utc)
    assert health.summary(now)["sleep"]["total_minutes"] == 370
    health.ingest(sleep_export(nap), 2)
    afternoon = datetime(2026, 1, 3, 21, tzinfo=timezone.utc)
    summary = health.summary(afternoon)
    assert summary["sleep"]["total_minutes"] == summary["sleep_minutes"] == 370
    assert datetime.fromisoformat(summary["sleep"]["end"]).hour == 13  # 08:30 Toronto
    detail = health.detail("sleep", afternoon)
    assert detail["sleep"]["total_minutes"] == 30
    assert detail["weekly"][-1]["total_minutes"] == 370


@pytest.mark.parametrize("raw", [False, True], ids=["summaries", "segments"])
def test_complete_fragmented_sleep_on_home_detail_and_briefing(tmp_path, raw):
    store = Scratchpad(tmp_path)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig(timezone="America/Toronto"))
    health.initialize()
    start = datetime.fromisoformat("2026-01-02T22:00:00-05:00")
    count, spacing, duration = (540, 1, 1) if raw else (9, 60, 40)
    entries = []
    for index in range(count):
        first = start + timedelta(minutes=index * spacing)
        end = first + timedelta(minutes=duration)
        if raw:
            entries.append({"start": first.isoformat(), "end": end.isoformat(), "value": "Core"})
        else:
            entries.append(sleep_export_part(first.isoformat(), end.isoformat(), duration))
    assert health.ingest(sleep_export(*entries), 2) == count
    morning = datetime.fromisoformat("2026-01-03T09:00:00-05:00")
    expected = count * duration
    for now in (morning, morning + timedelta(days=14)):
        summary = health.summary(now)
        assert summary["sleep_is_last_night"] == (now == morning)
        homepage = summary["sleep"]
        detail = health.detail("sleep", now)
        for record in (homepage, detail["sleep"]):
            assert datetime.fromisoformat(record["start"]) == start
            assert datetime.fromisoformat(record["end"]) == end
            assert record["total_minutes"] == record["in_bed_minutes"] == expected
            assert record["stages"]["core"] == expected
        assert detail["weekly"][-1]["total_minutes"] == (expected if now == morning else None)
    assert health.last_night_minutes(morning) == expected


def test_unsummarized_apple_unspecified_sleep_is_counted_in_hourly_chart(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig())
    health.initialize()
    assert health.ingest(sleep_export({"date": "2026-01-03 01:45:00 -0500",
        "endDate": "2026-01-03 02:30:00 -0500", "value": "Unspecified"}), 2) == 1
    sleep = health.detail("sleep", datetime(2026, 1, 3, 16, tzinfo=timezone.utc))
    assert sleep["sleep"]["total_minutes"] == 45
    assert [hour["sleep_minutes"] for hour in sleep["hourly"]] == [15, 30]
