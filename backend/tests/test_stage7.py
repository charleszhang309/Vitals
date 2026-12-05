import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import logging
from threading import Event as ThreadEvent, current_thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from xml.etree.ElementTree import fromstring
from zoneinfo import ZoneInfo

from caldav.lib import error as dav_error
from icalendar import Calendar
import httpx
import pytest
from fastapi import FastAPI

from backend.calendar_service import CalendarService, EventEdit, NewEvent, calendar_router, event_key
from backend.calendar_sources import CalDAVSource, EventCalendar, OAuthSource
from backend.config import CalendarConfig, CalendarSource, FinanceConfig, Settings
from backend.life import LifeStore
from backend.main import create_app
from backend.rates import RatePins, Rates
from backend.scratchpad import Scratchpad


def test_life_endpoints_persist_changes_and_reset_daily_state(tmp_path, monkeypatch):
    setting = Settings(health={"timezone": "America/Los_Angeles"})
    app = create_app(setting, tmp_path, static_dir=tmp_path / "no-static")
    scratch = Scratchpad(tmp_path)
    scratch.initialize()
    LifeStore(scratch.connect, ZoneInfo("America/Los_Angeles")).initialize()
    current = datetime(2026, 10, 15, 6, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(LifeStore, "day", lambda self, moment=None: (moment or current).astimezone(self.zone).date().isoformat())

    async def verify():
        nonlocal current
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            for path in ("/api/todos", "/api/habits"):
                item = (await client.post(path, json={"title": "First item"})).json()
                target = f"{path}/{item['id']}"
                assert (await client.patch(target, json={"title": "Renamed"})).status_code == 204
                assert (await client.put(target + "/check", json={"done": True})).status_code == 204
                assert (await client.get(path)).json()["items"] == [{"id": item["id"], "title": "Renamed", "done": True}]
                if path.endswith("habits"):
                    assert (await client.put(target + "/check", json={"done": False})).status_code == 204
                    assert not (await client.get(path)).json()["items"][0]["done"]
                    await client.put(target + "/check", json={"done": True})
            current += timedelta(minutes=2)
            assert not (await client.get("/api/todos")).json()["items"]
            assert (await client.delete("/api/todos/1")).status_code == 404
            assert not (await client.get("/api/habits")).json()["items"][0]["done"]
            assert (await client.delete("/api/habits/1")).status_code == 204
            assert not (await client.get("/api/habits")).json()["items"]
            fields = {"title": "Upcoming", "target_date": "2026-10-20", "note": "Fixture note"}
            saved = await client.post("/api/countdowns", json=fields)
            path = f"/api/countdowns/{saved.json()['id']}"
            assert (await client.get("/api/countdowns")).json()["items"][0]["days"] == 5
            fields["target_date"] = "2026-10-14"
            assert (await client.patch(path, json=fields)).status_code == 204
            assert (await client.get("/api/countdowns")).json()["items"][0]["days"] == -1
            assert (await client.delete(path)).status_code == 204
            sid = str(uuid4())
            payload = {"session_id": sid, "duration_minutes": 25, "completed_at": current.isoformat()}
            assert (await client.post("/api/focus", json=payload)).status_code == 201
            assert (await client.post("/api/focus", json=payload)).json()["total_minutes"] == 25
            assert (await client.patch(f"/api/focus/{sid}", json={"duration_minutes": 15})).status_code == 204
            assert (await client.get("/api/focus")).json()["total_minutes"] == 15
            assert (await client.delete(f"/api/focus/{sid}")).status_code == 204
            assert (await client.get("/api/focus")).json()["items"] == []
            for duration in (0, 181, 2.5, True):
                assert (await client.post("/api/focus", json={**payload, "duration_minutes": duration})).status_code == 422
            assert (await client.post("/api/focus", json={**payload, "duration_minutes": 180})).json()["total_minutes"] == 180
            assert (await client.post("/api/habits", json={"title": "Cross-site"},
                                      headers={"Origin": "https://foreign.test"})).status_code == 403

    asyncio.run(verify())


def test_rates_fetch_once_per_hour_and_serve_stale(monkeypatch):
    moment, calls, offline = 0, [], False
    monkeypatch.setattr("backend.rates.monotonic", lambda: moment)

    def upstream(request):
        assert request.url.params["base"] == "CAD" and request.url.params["quotes"] == "USD,CNY"
        calls.append(request.url.path)
        if offline:
            return httpx.Response(503)
        return httpx.Response(200, json=[{"base": "CAD", "quote": "USD", "date": "2026-01-02", "rate": .7}])

    async def verify():
        nonlocal moment, offline
        rates = Rates(FinanceConfig(base_currency="cad", target_currencies=["usd", "cny", "USD", "CAD"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            live, again = await asyncio.gather(rates.read(client), rates.read(client))
            assert live == again and len(calls) == 1
            assert live["rates"]["CAD"]["rate"] == 1 and live["rates"]["USD"]["date"] == "2026-01-02"
            moment += 3601
            offline = True
            assert (await rates.read(client))["status"] == "stale"
            assert (await rates.read(client))["rates"] == live["rates"] and len(calls) == 2

    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["google", "outlook"])
def test_cloud_calendar_reads_writes_and_refreshes(kind):
    now = datetime.now(timezone.utc).replace(hour=16, minute=0, second=0, microsecond=0)
    end = now + timedelta(hours=1)
    config = CalendarConfig(sources=[CalendarSource(id="cloud", name="测试日历", type=kind, client_id="fixture-client",
                                                    client_secret="fixture-secret", refresh_token="fixture-refresh")])
    google = kind == "google"
    token_host = "oauth2.googleapis.com" if google else "login.microsoftonline.com"
    fields = ({"summary": "Fixture event", "start": {"dateTime": now.isoformat()}, "end": {"dateTime": end.isoformat()},
               "location": "Fixture room", "description": "Fixture memo"} if google else {
                   "subject": "Fixture event", "start": {"dateTime": now.isoformat(), "timeZone": "UTC"},
                   "end": {"dateTime": end.isoformat(), "timeZone": "UTC"}, "location": {"displayName": "Fixture room"},
                   "body": {"contentType": "text", "content": "Fixture memo"}})
    events = {"one": {"id": "one", **fields}}
    calls = []
    token_calls = 0

    def upstream(request):
        nonlocal token_calls
        calls.append((request.method, request.url.path))
        if request.url.host == token_host:
            token_calls += 1
            assert b"grant_type=refresh_token" in request.content
            assert b"refresh_token=fixture-refresh" in request.content
            return httpx.Response(200, json={"access_token": f"fixture-access-{token_calls}", "expires_in": 3600})
        if request.headers["authorization"] == "Bearer fixture-access-1":
            return httpx.Response(401)
        if request.method == "GET" and request.url.path.endswith(("events", "calendarView")):
            assert ("singleEvents" if google else "startDateTime") in request.url.params
            return httpx.Response(200, json={"items" if google else "value": list(events.values())})
        if request.method == "POST":
            events["two"] = {"id": "two", **json.loads(request.content)}
            return httpx.Response(201, json=events["two"])
        identifier = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET":
            return httpx.Response(200, json=events[identifier])
        if request.method == "PATCH":
            patch_fields = json.loads(request.content)
            assert set(patch_fields) == {"summary" if google else "subject"}
            events[identifier].update(patch_fields)
            return httpx.Response(200, json=events[identifier])
        if request.method == "DELETE":
            del events[identifier]
            return httpx.Response(204)
        raise AssertionError("unexpected provider request")

    async def verify():
        service = CalendarService(config, ZoneInfo("UTC"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            result = await service.summary(client)
            assert token_calls == 2 and result["events"][0]["title"] == "Fixture event"
            assert "fixture-refresh" not in json.dumps(result) and "access_token" not in json.dumps(result)
            assert "notes" not in service.agenda(now)[0] and "location" not in service.agenda(now)[0]
            previous = len(calls)
            assert (await service.summary(client)) == result and len(calls) == previous
            added = await service.write(client, "cloud", NewEvent(source_id="cloud", title="Added", start=now.isoformat(), end=end.isoformat()))
            updated = await service.write(client, "cloud", EventEdit(title="Edited"), added["id"])
            assert updated["title"] == "Edited" and updated["start"] == now.isoformat()
            await service.write(client, "cloud", event_id=added["id"])
            assert len((await service.summary(client))["events"]) == 1
            all_day = await service.write(client, "cloud", NewEvent(source_id="cloud", title="All-day", all_day=True,
                                                                   start=now.date().isoformat(),
                                                                   end=(now.date() + timedelta(days=1)).isoformat()))
            assert all_day["all_day"] and all_day["start"] == now.date().isoformat()
            await service.close()

    asyncio.run(verify())


def test_calendar_late_unauthorized_response_keeps_rotated_token():
    config = CalendarSource(id="cloud", name="Calendar", type="google", client_id="fixture-client",
                            client_secret="fixture-secret", refresh_token="fixture-refresh")
    source = OAuthSource(config, ZoneInfo("UTC"))

    async def verify():
        stale_list_started, release = asyncio.Event(), asyncio.Event()
        token_calls = 0

        async def upstream(request):
            nonlocal token_calls
            if request.url.host == "oauth2.googleapis.com":
                token_calls += 1
                return httpx.Response(200, json={"access_token": f"token-{token_calls}", "expires_in": 3600})
            if request.headers["authorization"] == "Bearer token-1":
                if request.method == "GET":
                    stale_list_started.set()
                    await release.wait()
                return httpx.Response(401)
            return httpx.Response(200, json={"items": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            listing = asyncio.create_task(source.request(client, "GET", source.root))
            try:
                await asyncio.wait_for(stale_list_started.wait(), 1)
                await asyncio.wait_for(source.request(client, "POST", source.root), 1)
                release.set()
                assert await asyncio.wait_for(listing, 1) == {"items": []}
                assert token_calls == 2
            finally:
                listing.cancel()
                await asyncio.gather(listing, return_exceptions=True)

    asyncio.run(verify())


def ics_text(day, recurrence=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Fixture//EN\r\nBEGIN:VEVENT\r\nUID:sample\r\n"
            f"DTSTART:{day}T150000Z\r\nDTEND:{day}T160000Z\r\n{recurrence}"
            "SUMMARY:Fixture event\r\nLOCATION:Fixture place\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def test_ics_subscriptions_expand_and_degrade_without_write(tmp_path):
    now = datetime.now(timezone.utc)
    raw = ics_text(now.strftime("%Y%m%d"), "RRULE:FREQ=DAILY;COUNT=2\r\n")
    sources = CalendarConfig(sources=[CalendarSource(id="feed", name="只读日历", type="ics", url="webcal://calendar.example.invalid/demo.ics")])
    reachable = True

    def upstream(request):
        assert request.url.scheme == "https" and request.method == "GET"
        return httpx.Response(200, text=raw) if reachable else httpx.Response(503)

    async def verify():
        nonlocal reachable
        app = create_app(Settings(calendar=sources), tmp_path, static_dir=tmp_path / "no-static")
        async with (httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client):
            app.state.external_client = upstream_client
            reply = await client.get("/api/calendar/events")
            assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
            result = reply.json()
            assert len(result["events"]) == 2
            assert all(not event["writable"] for event in result["events"])
            assert len({event["id"] for event in result["events"]}) == 2
            assert "calendar.example.invalid" not in json.dumps(result)
            assert (await client.delete(f"/api/calendar/events/feed/{result['events'][0]['id']}")).status_code == 403
            reachable = False
            stale = (await client.get("/api/calendar/events?refresh=1")).json()
            assert stale["events"] == result["events"] and stale["sources"][0]["status"] == "stale"

    asyncio.run(verify())


def test_caldav_edit_delete_and_recurring_occurrence(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    initial_day = now.strftime("%Y%m%d")
    instant = datetime.fromisoformat(f"{now.date().isoformat()}T15:00:00+00:00")
    zone = ZoneInfo("UTC")
    items = {}

    class RemoteEvent:
        def __init__(self, uid, data):
            self.uid, self.data = uid, data

        def save(self, raw_data, no_create):
            assert no_create
            self.data = raw_data

        def delete(self):
            del items[self.uid]

    class RemoteCalendar:
        def save_event(self, data, **options):
            uid = str(Calendar.from_ical(data).get("UID") or Calendar.from_ical(data).walk("VEVENT")[0]["UID"])
            if options.get("no_overwrite") and uid in items:
                raise dav_error.ConsistencyError("already exists")
            items[uid] = RemoteEvent(uid, f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{data}END:VCALENDAR\r\n")

        def search(self, **params):
            assert params["event"] and not params["expand"]
            return list(items.values())

        def event_by_uid(self, uid):
            return items[uid]

    monkeypatch.setattr(CalDAVSource, "calendars", lambda self, scan_remaining=None, failed_children=None: nullcontext([
        EventCalendar(RemoteCalendar(), "fixture", True, True),
    ]))
    sources = CalendarConfig(sources=[CalendarSource(id="apple", name="测试 iCloud", type="icloud")])
    items["sample"] = RemoteEvent("sample", ics_text(initial_day, "RRULE:FREQ=DAILY;COUNT=2\r\n"))

    async def verify():
        service = CalendarService(sources, zone, Scratchpad(tmp_path).connect)
        draft = NewEvent(source_id="apple", operation_id=uuid4(), title="Standalone", start=instant.isoformat(),
                         end=(instant + timedelta(hours=1)).isoformat())
        one = await service.write(None, "apple", draft)
        assert await service.write(None, "apple", draft) == one
        assert len(items) == 2
        assert any(event["id"] == one["id"] for event in (await service.summary(None))["events"])
        remote = items[str(draft.operation_id)]
        remote.data = remote.data.replace("SUMMARY:Standalone", "SUMMARY:")
        moved = await service.write(None, "apple", EventEdit(location="Office"), one["id"])
        assert moved["title"] == "" and moved["location"] == "Office"
        two = await service.write(None, "apple", EventEdit(title="Changed"), one["id"])
        assert two["title"] == "Changed"
        await service.write(None, "apple", event_id=one["id"])
        original, later = (await service.summary(None, refresh=True))["events"]
        updated = await service.write(None, "apple", EventEdit(title="Override"), later["id"])
        assert updated["title"] == "Override"
        assert len(Calendar.from_ical(items["sample"].data).walk("VEVENT")) == 2
        await service.write(None, "apple", event_id=later["id"])
        assert (await service.summary(None))["events"] == [original]
        await service.close()

    asyncio.run(verify())


def test_caldav_ambiguous_create_keeps_child_across_restart(tmp_path, monkeypatch):
    config = CalendarSource(id="apple", name="iCloud", type="icloud")
    connect = Scratchpad(tmp_path).connect
    first, other = Mock(), Mock()
    children = [EventCalendar(first, "first", True, True), EventCalendar(other, "other", True, True)]
    monkeypatch.setattr(CalDAVSource, "calendars", lambda self: nullcontext(children))
    zone = ZoneInfo("UTC")
    start = datetime.now(zone)
    fields = {"title": "Test", "start": start, "end": start + timedelta(hours=1),
              "operation_id": uuid4(), "location": "", "notes": "", "all_day": False}
    first.save_event.side_effect = OSError("lost response")
    with pytest.raises(OSError):
        CalDAVSource(config, zone, connect).create_sync(fields)
    expected = first.save_event.call_args.args[0]
    children.pop(0)
    restarted = CalDAVSource(config, zone, connect)
    with pytest.raises(OSError):
        restarted.create_sync(fields)
    children.append(EventCalendar(first, "first", True, True))
    first.save_event.side_effect = dav_error.ConsistencyError("exists")
    first.event_by_uid.return_value.data = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{expected}END:VCALENDAR\r\n"
    assert restarted.create_sync(fields)["title"] == "Test"
    first.event_by_uid.assert_called_once_with(str(fields["operation_id"]))
    other.save_event.assert_not_called()


def test_refresh_scan_uses_its_own_worker_deadline(monkeypatch):
    from backend.calendar_sources import write_deadline
    source = CalDAVSource(CalendarSource(id="apple", name="iCloud", type="icloud"), ZoneInfo("UTC"))
    monkeypatch.setattr(source, "scan", lambda *_: [])
    async def refresh():
        token = write_deadline.set(1)
        try:
            assert await source.list(None, None, None) == []
        finally:
            write_deadline.reset(token)
    asyncio.run(refresh())


def test_denied_child_falls_back_and_retry_after_zip_restore_uses_same_child(tmp_path, monkeypatch):
    from pathlib import Path
    from threading import Lock
    from backend.backup import Backups
    from backend.tests.test_backup_portability import fixture_hub

    hub = fixture_hub(tmp_path / "source")
    config = CalendarSource(id="apple", name="iCloud", type="icloud")
    zone = ZoneInfo("UTC")
    now = datetime.now(zone)
    fields = dict(title="Meeting", start=now, end=now + timedelta(hours=1),
                  operation_id=uuid4(), all_day=False, location="", notes="")
    first, second = Mock(), Mock()
    first.save_event.side_effect = dav_error.AuthorizationError("denied")
    children = [EventCalendar(first, "first", True, True), EventCalendar(second, "second", True, True)]
    monkeypatch.setattr(CalDAVSource, "calendars", lambda self: nullcontext(children))
    saved = CalDAVSource(config, zone, hub.store.connect).create_sync(fields)
    first.save_event.assert_called_once()
    second.save_event.assert_called_once()

    fresh = Backups(Scratchpad(tmp_path / "fresh"), tmp_path / "fresh", Lock())
    response = hub.export()
    try:
        with Path(response.path).open("rb") as stream:
            fresh.stage(stream)
    finally:
        response.directory.cleanup()
    # The previously denied child now permits creation. A retry must still find
    # the event in the second child, even on another hub.
    first.save_event.side_effect = None
    ical = second.save_event.call_args.args[0]
    second.save_event.side_effect = dav_error.ConsistencyError("exists")
    second.event_by_uid.return_value.data = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{ical}END:VCALENDAR\r\n"
    with fresh.restore_on_startup():
        assert CalDAVSource(config, zone, fresh.store.connect).create_sync(fields)["id"] == saved["id"]
    first.save_event.assert_called_once()
    second.event_by_uid.assert_called_once_with(str(fields["operation_id"]))


@pytest.mark.parametrize("persistent", [True, False])
def test_calendar_target_binding_survives_changed_discovery_order(tmp_path, persistent):
    source = CalDAVSource(CalendarSource(id="apple", name="iCloud", type="icloud"), ZoneInfo("UTC"),
                          Scratchpad(tmp_path).connect if persistent else None)
    first = EventCalendar(None, "first", True, True)
    second = EventCalendar(None, "second", True, True)
    operation = uuid4()
    assert source.create_target(operation, [first, second]) == "first"
    assert source.create_target(operation, [second]) == "first"
    assert source.create_target(operation, []) == "first"
    assert source.create_target(uuid4(), [second, first]) == "second"


@pytest.mark.parametrize("prior_result", ["exists", "absent", "unknown"])
def test_caldav_retry_when_bound_child_becomes_read_only(monkeypatch, prior_result):
    source = CalDAVSource(CalendarSource(id="apple", name="iCloud", type="icloud"), ZoneInfo("UTC"))
    first, second = Mock(), Mock()
    children = [EventCalendar(first, "first", True, True), EventCalendar(second, "second", True, True)]
    monkeypatch.setattr(source, "calendars", lambda: nullcontext(children))
    now = datetime.now(timezone.utc)
    fields = dict(title="Meeting", start=now, end=now + timedelta(hours=1), operation_id=uuid4())
    first.save_event.side_effect = OSError("reply lost")
    with pytest.raises(OSError):
        source.create_sync(fields)
    children[0] = EventCalendar(first, "first", False, False)
    if prior_result == "unknown":
        first.event_by_uid.side_effect = dav_error.AuthorizationError("read denied")
        with pytest.raises(dav_error.AuthorizationError):
            source.create_sync(fields)
        second.save_event.assert_not_called()
        return
    if prior_result == "absent":
        first.event_by_uid.side_effect = dav_error.NotFoundError("missing")
    else:
        ical = first.save_event.call_args.args[0]
        first.event_by_uid.return_value.data = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{ical}END:VCALENDAR\r\n"
    assert source.create_sync(fields)["title"] == "Meeting"
    assert second.save_event.call_count == int(prior_result == "absent")


def test_icloud_scans_all_event_calendars_and_writes_to_owner(monkeypatch):
    zone = ZoneInfo("UTC")
    start = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    day = start.strftime("%Y%m%d")

    class RemoteCalendar:
        def __init__(self, name, privilege, component="VEVENT"):
            self.id = self.name = name
            self.url = f"https://fixture.invalid/{name}/"
            self.privilege, self.component = privilege, component
            self.calls = []

        def get_supported_components(self):
            return [self.component]

        def get_properties(self, props, *, parse_props):
            assert not parse_props
            return {props[0].tag: fromstring(
                f'<current-user-privilege-set xmlns="DAV:"><privilege><{self.privilege}/></privilege></current-user-privilege-set>'
            )}

        def search(self, **params):
            assert params["event"]
            self.calls.append("search")
            return [self.event_by_uid("sample", reading=True)]

        def event_by_uid(self, uid, *, reading=False):
            assert uid == "sample"
            calendar = self
            if not reading:
                self.calls.append("lookup")

            class RemoteEvent:
                data = ics_text(day).replace("SUMMARY:Fixture event", f"SUMMARY:{calendar.name}")

                def save(self, *, raw_data, no_create):
                    assert no_create
                    assert Calendar.from_ical(raw_data).walk("VEVENT")[0]["SUMMARY"] == "Edited"
                    calendar.calls.append("edit")

                def delete(self):
                    calendar.calls.append("delete")

            return RemoteEvent()

        def save_event(self, data, **options):
            assert Calendar.from_ical(data.decode() if isinstance(data, bytes) else data).get("SUMMARY") == "New"
            self.calls.append("create")

    reminders = RemoteCalendar("Reminders", "write", "VTODO")
    public = RemoteCalendar("Public", "read")
    home = RemoteCalendar("Home", "write")
    work = RemoteCalendar("Work", "write")

    class Principal:
        def calendars(self):
            return [reminders, public, home, work]

    class Connection:
        session = SimpleNamespace(request=Mock())

        def principal(self):
            return Principal()

    monkeypatch.setattr("backend.calendar_sources.caldav.DAVClient", lambda **_: nullcontext(Connection()))
    config = CalendarSource(id="apple", name="iCloud", type="icloud", apple_id="fixture", app_password="fixture")
    provider = CalDAVSource(config, zone)
    result = provider.scan(start, end)
    assert len({event["id"] for event in result}) == 3
    assert [event["title"] for event in result] == ["Public", "Home", "Work"]
    assert [event["writable"] for event in result] == [False, True, True]
    fields = {"title": "New", "location": "", "notes": "", "start": start, "end": end, "all_day": False}
    created = provider.create_sync(fields)
    assert created["id"].partition("\x1f")[0] == result[1]["id"].partition("\x1f")[0]
    identifier = result[2]["id"]
    assert provider.update_sync(identifier, {"title": "Edited"}, {"title"})["title"] == "Edited"
    provider.delete_sync(identifier)
    assert reminders.calls == []
    assert public.calls == ["search"]
    assert home.calls == ["search", "create"]
    assert work.calls == ["search", "lookup", "edit", "lookup", "delete"]
    # Partial refresh retains only the failed child's old events.
    async def check_partial(local):
        service = CalendarService(CalendarConfig(sources=[config]), zone)
        state = service.sources[config.id]
        await service.refresh_state(None, state, start, end)
        local.setattr(work, "search", Mock(side_effect=OSError("offline")))
        local.setattr(home, "search", lambda **kw: [])
        await service.refresh_state(None, state, start, end)
        assert state.status == "stale"
        assert sorted(row["title"] for row in state.events) == ["Public", "Work"]
        await service.close()
    with monkeypatch.context() as local:
        asyncio.run(check_partial(local))

    single = CalDAVSource(config.model_copy(update={"calendar_id": "Work"}), zone)
    assert [event["id"] for event in single.scan(start, end)] == [identifier]


def test_icloud_sync_failure_logs_only_safe_details(monkeypatch, caplog):
    class Connection:
        session = SimpleNamespace(request=Mock())

        def principal(self):
            logging.getLogger("caldav").warning("private provider diagnostics")
            raise dav_error.AuthorizationError(url="https://calendar.example.invalid/private", reason="fixture password",
                                               body="private calendar response", status=401)

    def connect(**options):
        assert options["timeout"] == 8 and not options["rate_limit_handle"]
        return nullcontext(Connection())

    monkeypatch.setattr("backend.calendar_sources.caldav.DAVClient", connect)
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="Private account", type="icloud",
                                                    apple_id="fixture@example.invalid", app_password="fixture password")])
    service = CalendarService(config, ZoneInfo("UTC"))
    with caplog.at_level(logging.INFO):
        result = asyncio.run(service.summary(None))

    assert result["sources"][0]["status"] == "unavailable"
    assert "apple (icloud)" in caplog.text and "AuthorizationError" in caplog.text and "HTTP 401" in caplog.text
    for private in ("Private account", "calendar.example.invalid", "fixture@example.invalid", "fixture password",
                    "private calendar response", "private provider diagnostics"):
        assert private not in caplog.text


def test_icloud_scan_limits_requests_to_remaining_deadline(monkeypatch):
    now = 100
    timeouts = []

    def request(*_args, timeout):
        nonlocal now
        timeouts.append(timeout)
        now += 5 if len(timeouts) == 1 else 1

    session = SimpleNamespace(request=request)

    def principal():
        for _ in range(3):
            session.request("PROPFIND", "https://caldav.icloud.com")

    monkeypatch.setattr("backend.calendar_sources.monotonic", lambda: now)
    monkeypatch.setattr("backend.calendar_sources.caldav.DAVClient", lambda **_: nullcontext(
        SimpleNamespace(session=session, principal=principal)))
    config = CalendarSource(id="apple", name="iCloud", type="icloud", apple_id="fixture", app_password="fixture")
    source = CalDAVSource(config, ZoneInfo("UTC"))
    start = datetime.now(timezone.utc)
    with pytest.raises(TimeoutError, match="deadline"):
        source.scan(start, start + timedelta(days=1), deadline=106)
    assert timeouts == [6, 1]


def test_calendar_shutdown_stops_running_caldav_scan(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud",
                                                    apple_id="fixture", app_password="fixture")])
    service = CalendarService(config, ZoneInfo("UTC"))
    finished, release = ThreadEvent(), ThreadEvent()
    requests = []

    async def verify():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def request(method, _url, *, timeout):
            requests.append((method, current_thread().daemon))
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)

        session = SimpleNamespace(request=request)

        def principal():
            try:
                session.request("PROPFIND", "https://caldav.icloud.com")
                session.request("REPORT", "https://caldav.icloud.com")
            finally:
                finished.set()

        monkeypatch.setattr("backend.calendar_sources.caldav.DAVClient", lambda **_: nullcontext(
            SimpleNamespace(session=session, principal=principal)))
        start, end = service.bounds(datetime.now(timezone.utc))
        task = service.schedule_refresh(None, service.sources["apple"], start, end)
        try:
            await asyncio.wait_for(started.wait(), 2)
            await service.close()
            assert task.cancelled()
        finally:
            release.set()
            assert await asyncio.to_thread(finished.wait, 2)
        assert requests == [("PROPFIND", True)]

    asyncio.run(verify())


def test_caldav_cancelled_scan_keeps_worker_slot_until_request_returns(monkeypatch):
    source = CalDAVSource(CalendarSource(id="apple", name="iCloud", type="icloud"), ZoneInfo("UTC"))
    release = ThreadEvent()

    async def verify():
        loop = asyncio.get_running_loop()
        started = asyncio.Queue()
        start = datetime(2026, 11, 25, tzinfo=timezone.utc)
        windows = [start + timedelta(days=index) for index in range(6)]

        def scan(first, _end, cancelled, _deadline):
            loop.call_soon_threadsafe(started.put_nowait, (first, cancelled))
            assert release.wait(3)
            return [first]

        monkeypatch.setattr(source, "scan", scan)

        async def fetch(first):
            return await source.list(None, first, first + timedelta(days=1))

        scans = [asyncio.create_task(fetch(first)) for first in windows[:4]]
        try:
            running = {}
            for _ in scans:
                first, cancelled = await asyncio.wait_for(started.get(), 1)
                running[first] = cancelled
            assert set(running) == set(windows[:4])
            scans[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await scans[0]
            assert running[windows[0]].is_set()

            with monkeypatch.context() as patch:
                patch.setattr("backend.calendar_sources.CALDAV_SCAN_TIMEOUT", 0.05)
                with pytest.raises(TimeoutError):
                    await fetch(windows[4])
            with monkeypatch.context() as patch:
                patch.setattr("backend.calendar_sources.CALDAV_SCAN_TIMEOUT", 0.03)
                dispatch = Mock()
                patch.setattr(source, "create_sync", dispatch)
                with pytest.raises(TimeoutError):
                    await source.create(None, {})
            assert started.empty()

            release.set()
            assert await asyncio.wait_for(fetch(windows[5]), 1) == [windows[5]]
            assert started.get_nowait()[0] == windows[5]
            assert started.empty() and scans[0].cancelled()
            dispatch.assert_not_called()
        finally:
            release.set()
            await asyncio.gather(*scans, return_exceptions=True)

    asyncio.run(verify())


def test_calendar_coalesces_overlapping_explicit_refreshes(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    now = datetime(2026, 11, 25, 13, tzinfo=timezone.utc)

    async def verify():
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def upstream(_client, _start, _end):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return []

        monkeypatch.setattr(service.sources["apple"].adapter, "list", upstream)
        first = asyncio.create_task(service.summary(None, refresh=True, now=now))
        await started.wait()
        second = asyncio.create_task(service.summary(None, refresh=True, now=now))
        await asyncio.sleep(0)
        release.set()
        assert (await first) == (await second)
        assert calls == 1
        await service.summary(None, refresh=True, now=now)
        assert calls == 2

    asyncio.run(verify())


def test_calendar_refresh_ranges_do_not_coalesce_across_midnight(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    before = datetime(2026, 11, 25, 23, 59, tzinfo=timezone.utc)
    after = before + timedelta(minutes=2)
    old_bounds, new_bounds = service.bounds(before), service.bounds(after)
    event = {"id": "added-day", "title": "Newly visible day", "start": old_bounds[1],
             "end": old_bounds[1] + timedelta(hours=1), "location": "", "notes": "", "all_day": False}
    old_event = {**event, "id": "old-day", "title": "Previous day", "start": old_bounds[0],
                 "end": old_bounds[0] + timedelta(hours=1)}

    async def verify():
        started, release = asyncio.Event(), asyncio.Event()

        async def upstream(_client, start, end):
            if (start, end) == old_bounds:
                started.set()
                await release.wait()
                return [old_event]
            return [event]

        fetch = AsyncMock(side_effect=upstream)
        monkeypatch.setattr(service.sources["apple"].adapter, "list", fetch)
        yesterday = asyncio.create_task(service.summary(None, refresh=True, now=before))
        try:
            await asyncio.wait_for(started.wait(), 1)
            today = asyncio.create_task(service.summary(None, now=after))
            await asyncio.sleep(0)
            release.set()
            old_summary, new_summary = await asyncio.wait_for(asyncio.gather(yesterday, today), 1)
            assert [item["title"] for item in old_summary["events"]] == [old_event["title"]]
            assert [item["title"] for item in new_summary["events"]] == [event["title"]]
            assert [call.args[1:] for call in fetch.await_args_list] == [old_bounds, new_bounds]
        finally:
            await service.close()

    asyncio.run(verify())


def test_calendar_fresh_cache_returns_during_manual_refresh(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    now = datetime(2026, 11, 25, 13, tzinfo=timezone.utc)
    state = service.sources["apple"]
    event = {"id": "cached", "title": "Cached event", "start": now, "end": now + timedelta(hours=1),
             "location": "", "notes": "", "all_day": False}

    async def verify():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_list(*_args):
            started.set()
            await release.wait()
            return []

        monkeypatch.setattr(state.adapter, "list", AsyncMock(return_value=[event]))
        cached = await service.summary(None, now=now)
        monkeypatch.setattr(state.adapter, "list", slow_list)
        manual = asyncio.create_task(service.summary(None, refresh=True, now=now))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert await asyncio.wait_for(service.summary(None, now=now), 1) == cached
            assert not manual.done()
            release.set()
            assert (await asyncio.wait_for(manual, 1))["events"] == []
        finally:
            await service.close()
            await asyncio.gather(manual, return_exceptions=True)

    asyncio.run(verify())


def test_calendar_invalidations_bound_refresh_and_coalesce_backoff(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    now = datetime(2026, 11, 25, 13, tzinfo=timezone.utc)
    bounds = service.bounds(now)
    state = service.sources["apple"]
    event = {"id": "optimistic", "title": "Optimistic event", "start": now, "end": now + timedelta(hours=1),
             "location": "", "notes": "", "all_day": False}

    async def verify():
        timers = []
        loop = asyncio.get_running_loop()
        call_later = loop.call_later

        def capture_retry(delay, callback, *args, context=None):
            if delay not in (2, 5, 15):
                return call_later(delay, callback, *args, context=context)
            handle = call_later(3600, callback, *args, context=context)
            timers.append((delay, handle, callback, args))
            return handle

        async def invalidated(*_args):
            await asyncio.sleep(0)
            async with state.lock:
                state.events = [event]
                state.write_generation += 1
                state.write_range = bounds
            return []

        fetch = AsyncMock(side_effect=invalidated)
        monkeypatch.setattr(loop, "call_later", capture_retry)
        monkeypatch.setattr(state.adapter, "list", fetch)
        try:
            result = await asyncio.wait_for(service.summary(None, refresh=True, now=now), 1)
            assert fetch.await_count == 3
            assert [item["title"] for item in result["events"]] == [event["title"]]
            assert (await service.summary(None, now=now))["events"] == result["events"]
            assert fetch.await_count == 3
            assert (await service.summary(None, refresh=True, now=now))["events"] == result["events"]
            assert fetch.await_count == 6 and [timer[0] for timer in timers] == [2]

            for index, next_delay in enumerate((5, 15, 15)):
                _, handle, callback, args = timers[index]
                handle.cancel()
                callback(*args)
                await asyncio.wait_for(state.refresh_tasks[bounds], 1)
                assert state.events == [event] and fetch.await_count == 9 + index * 3
                assert len(timers) == index + 2 and timers[-1][0] == next_delay

            fetch.side_effect = None
            fetch.return_value = [event]
            await service.summary(None, refresh=True, now=now)
            assert timers[-1][1].cancelled()
            fetch.side_effect = invalidated
            await service.summary(None, refresh=True, now=now)
            assert timers[-1][0] == 2
        finally:
            await service.close()
        assert all(timer[1].cancelled() for timer in timers)

    asyncio.run(verify())


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_calendar_writes_return_and_update_cache_during_failed_refresh(monkeypatch, caplog, operation):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    state = service.sources["apple"]
    bounds = service.bounds(datetime.now(timezone.utc))
    start, _ = bounds
    existing = {"id": "event", "title": "Before", "start": start, "end": start + timedelta(hours=1),
                "location": "", "notes": "", "all_day": False}
    written = {**existing, "title": "After"}
    state.events = [] if operation == "create" else [existing]
    state.cache_range = bounds
    monkeypatch.setattr(state.adapter, "create", AsyncMock(return_value=written))
    monkeypatch.setattr(state.adapter, "get", AsyncMock(return_value=existing))
    monkeypatch.setattr(state.adapter, "update", AsyncMock(return_value=written))
    monkeypatch.setattr(state.adapter, "delete", AsyncMock())

    async def verify():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_list(*_args):
            started.set()
            await release.wait()
            raise OSError("private provider error")

        upstream = AsyncMock(side_effect=slow_list)
        monkeypatch.setattr(state.adapter, "list", upstream)
        event_id = event_key(existing["id"])
        if operation == "create":
            payload = NewEvent(source_id="apple", title="After", start=start.isoformat(), end=written["end"].isoformat())
            write = service.write(None, "apple", payload)
        elif operation == "update":
            write = service.write(None, "apple", EventEdit(title="After"), event_id)
        else:
            write = service.write(None, "apple", event_id=event_id)

        try:
            result = await asyncio.wait_for(write, 1)
            await asyncio.wait_for(started.wait(), 1)
            assert not state.refresh_tasks[bounds].done()
            if operation == "delete":
                assert result is None
            else:
                assert result["title"] == "After"
            assert state.events == ([] if operation == "delete" else [written])
            cached = await asyncio.wait_for(service.summary(None), 1)
            assert cached["events"] == ([] if result is None else [result])
            manual = asyncio.create_task(service.summary(None, refresh=True))
            await asyncio.sleep(0)
            release.set()
            assert (await asyncio.wait_for(manual, 1))["events"] == cached["events"]
            upstream.assert_awaited_once()
        finally:
            await service.close()

    with caplog.at_level(logging.INFO):
        asyncio.run(verify())
    assert "OSError" in caplog.text and "private provider error" not in caplog.text


def test_calendar_write_during_refresh_drops_stale_snapshot_and_reconciles(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    state = service.sources["apple"]
    bounds = service.bounds(datetime.now(timezone.utc))
    start, _ = bounds
    end = start + timedelta(hours=1)
    event = {"id": "event", "title": "First write", "start": start, "end": end,
             "location": "", "notes": "", "all_day": False}
    monkeypatch.setattr(state.adapter, "create", AsyncMock(return_value=event))
    delete = AsyncMock()
    monkeypatch.setattr(state.adapter, "delete", delete)

    async def verify():
        started, release, reconciling, finish = (asyncio.Event() for _ in range(4))

        async def slow_snapshot(*_args):
            started.set()
            await release.wait()
            return [event]

        async def current_snapshot(*_args):
            reconciling.set()
            await finish.wait()
            return []

        fetch = AsyncMock(side_effect=slow_snapshot)
        monkeypatch.setattr(state.adapter, "list", fetch)
        payload = NewEvent(source_id="apple", title=event["title"], start=start.isoformat(), end=end.isoformat())
        try:
            created = await service.write(None, "apple", payload)
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(service.write(None, "apple", event_id=created["id"]), 1)
            delete.assert_awaited_once_with(None, event["id"])
            assert (await service.summary(None))["events"] == []
            fetch.side_effect = current_snapshot
            release.set()
            await asyncio.wait_for(reconciling.wait(), 1)
            assert state.events == []
            finish.set()
            await asyncio.wait_for(state.refresh_tasks[bounds], 1)
            assert (await service.summary(None))["events"] == []
            assert fetch.await_count == 2
        finally:
            await service.close()

    asyncio.run(verify())


def test_calendar_create_returns_local_date_outside_list_window(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("America/Toronto"))
    future = (datetime.now(timezone.utc) + timedelta(days=20)).replace(hour=0, minute=30)
    adapter = service.sources["apple"].adapter

    async def create(_client, values):
        return {**values, "id": "future"}

    monkeypatch.setattr(adapter, "create", create)
    monkeypatch.setattr(adapter, "list", AsyncMock(return_value=[]))
    app = FastAPI()
    app.state.external_client = None
    app.include_router(calendar_router(service))

    async def verify():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
            reply = await client.post("/api/calendar/events", json={
                "source_id": "apple", "title": "Future event", "start": future.isoformat(),
                "end": (future + timedelta(hours=1)).isoformat(),
            })
            assert reply.status_code == 201
            assert reply.json()["date"] == future.astimezone(service.zone).date().isoformat()
            assert reply.json()["start"] == future.isoformat()
            assert (await client.get("/api/calendar/events")).json()["events"] == []
            await service.close()

    asyncio.run(verify())


def test_pinned_rates_order_limit_and_persistence(tmp_path):
    settings = Settings()
    app = create_app(settings, tmp_path)
    store = Scratchpad(tmp_path)
    store.initialize()
    pins = RatePins(store.connect, settings.finance)
    pins.initialize()

    def upstream(request):
        base = request.url.params["base"]
        return httpx.Response(200, json=[{"base": base, "quote": target, "rate": 2.5, "date": "2026-01-02"}
                                        for target in request.url.params["quotes"].split(",")])

    async def verify():
        async with (httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as external,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client):
            app.state.external_client = external
            snapshot = (await client.get("/api/rates")).json()
            assert [(item["base"], item["target"]) for item in snapshot["pins"]] == [("CAD", "CNY"), ("CAD", "USD")]
            assert snapshot["pins"][0]["rate"] == 2.5
            assert {"JPY", "HKD", "CAD"} <= set(snapshot["currencies"])
            assert (await client.get("/api/rates/quote?base=JPY&target=CAD")).json()["rate"] == 2.5
            assert (await client.get("/api/rates/quote?base=USD&target=USD")).json()["rate"] == 1
            for target in ("JPY", "GBP", "EUR"):
                assert (await client.post("/api/rates/pins", json={"base": "USD", "target": target})).status_code == 200
            full = (await client.post("/api/rates/pins", json={"base": "CAD", "target": "EUR"}))
            assert full.status_code == 409
            assert (await client.post("/api/rates/pins", json={"base": "CAD", "target": "USD"})).status_code == 200
            moved = (await client.patch("/api/rates/pins/CAD/USD", json={"direction": "up"})).json()
            assert moved["pins"][0] == {"base": "CAD", "target": "USD"}
            assert (await client.patch("/api/rates/pins/CAD/USD", json={"direction": "down"})).json()["pins"][0]["target"] == "CNY"
            assert (await client.delete("/api/rates/pins/CAD/CNY")).status_code == 200
            assert (await client.get("/api/rates")).json()["pins"][0]["target"] == "USD"
            reloaded = RatePins(Scratchpad(tmp_path).connect, settings.finance)
            reloaded.initialize()
            assert len(reloaded.list()) == 4 and reloaded.list()[0]["target"] == "USD"
            for pair in reloaded.list():
                assert (await client.delete(f"/api/rates/pins/{pair['base']}/{pair['target']}")).status_code == 200
            reloaded.initialize()
            assert not reloaded.list()

    asyncio.run(verify())


def test_expired_caldav_create_never_runs_after_source_lock_is_released(monkeypatch):
    config = CalendarConfig(sources=[CalendarSource(id="apple", name="iCloud", type="icloud")])
    service = CalendarService(config, ZoneInfo("UTC"))
    state = service.sources["apple"]
    create = AsyncMock()
    monkeypatch.setattr(state.adapter, "create", create)
    monkeypatch.setattr("backend.calendar_sources.CALDAV_SCAN_TIMEOUT", 0.02)
    draft = NewEvent(source_id="apple", operation_id=uuid4(), title="Test", all_day=True,
                     start="2026-12-01", end="2026-12-02")
    async def exercise():
        from fastapi import HTTPException
        async with state.lock:
            with pytest.raises(HTTPException) as failure:
                await service.write(None, "apple", draft)
            assert failure.value.status_code == 502
        create.assert_not_called()
        await service.close()
    asyncio.run(exercise())
