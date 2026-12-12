import asyncio
from base64 import b32hexdecode
from contextlib import nullcontext
from datetime import date
import json
from unittest.mock import Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
import httpx
from icalendar import Calendar, Event
import pytest

from backend.calendar_service import CalendarService, EventEdit, NewEvent, event_key
from backend.calendar_sources import CALENDAR_SEPARATOR, EventCalendar
from backend.config import CalendarConfig, CalendarSource


def calendar(kind):
    source = CalendarSource(id="work", name="Work", type=kind)
    service = CalendarService(CalendarConfig(sources=[source]), ZoneInfo("UTC"))
    state = service.sources["work"]
    if kind != "icloud":
        state.adapter.token = "fixture"
        state.adapter.expires = float("inf")
    return service, state


@pytest.mark.parametrize("kind,content", [
    ("outlook", {"body": {"contentType": "HTML", "content": "<b>Full notes</b>"}, "bodyPreview": "Full"}),
    ("outlook", {"bodyPreview": "Full"}),
    ("outlook", {"body": {"contentType": "text", "content": "x" * 8001}}),
    ("google", {"description": "x" * 8001}),
], ids=["html", "preview-only", "long-text", "long-description"])
def test_latest_notes_are_protected_but_other_fields_can_change(kind, content):
    service, state = calendar(kind)
    google = kind == "google"
    title = "summary" if google else "subject"
    event = {"id": "one", title: "Meeting", "start": {"dateTime": "2026-12-10T10:00:00Z"},
             "end": {"dateTime": "2026-12-10T11:00:00Z"}}
    complete = {"description": "old"} if google else {"body": {"contentType": "text", "content": "old"}}
    state.events = [state.adapter.normalize({**event, **complete})]
    event.update(content)
    requests = []

    def upstream(request):
        requests.append(request.method)
        if request.method == "PATCH":
            patch = json.loads(request.content)
            assert set(patch) == {title, "start", "end"} | (set() if google else {"isAllDay"})
            event.update(patch)
        return httpx.Response(200, json=event)

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            key = event_key("one")
            with pytest.raises(HTTPException) as caught:
                await service.write(client, "work", EventEdit(notes=""), key)
            assert caught.value.status_code == 403
            assert requests == ["GET"]
            edit = EventEdit(title="Moved", end="2026-12-10T12:00:00Z")
            result = await service.write(client, "work", edit, key)
            assert result["writable"] and result["notes_read_only"]
            assert result["notes"] == content.get("bodyPreview", "x" * 8000)
            assert result["title"] == "Moved" and result["end"].endswith("12:00:00+00:00")
            await service.close()

    asyncio.run(verify())


def test_complete_outlook_text_at_limit_is_editable():
    service, state = calendar("outlook")
    event = {"id": "one", "subject": "Meeting", "start": {"dateTime": "2026-12-10T10:00:00Z"},
             "end": {"dateTime": "2026-12-10T11:00:00Z"}, "bodyPreview": "short",
             "body": {"contentType": "Text", "content": "x" * 8000}}
    state.events = [state.adapter.normalize(event)]

    def upstream(request):
        if request.method == "PATCH":
            patch = json.loads(request.content)
            assert patch == {"body": {"contentType": "text", "content": "New"}}
            event.update(patch)
        return httpx.Response(200, json=event)

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            result = await service.write(client, "work", EventEdit(notes="New"), event_key("one"))
            assert not result["notes_read_only"] and result["notes"] == "New"
            await service.close()

    asyncio.run(verify())


def test_caldav_rechecks_notes_on_final_read_and_preserves_full_description():
    service, state = calendar("icloud")
    remote = Mock()
    child = EventCalendar(remote, "child", True, True)
    state.adapter.calendars = lambda: nullcontext([child])
    component = Event()
    component.add("uid", "one")
    component.add("dtstart", date(2026, 12, 10))
    document = Calendar()
    document.add_component(component)
    short = Mock(data=document.to_ical())
    component.add("description", "x" * 8001)
    long = Mock(data=document.to_ical())
    remote.event_by_uid.side_effect = [short, short, long, long, long]
    identifier = "child" + CALENDAR_SEPARATOR + "one"
    state.events = [state.adapter.read_sync(identifier)]

    async def verify():
        key = event_key(identifier)
        with pytest.raises(HTTPException) as caught:
            await service.write(None, "work", EventEdit(notes="Replace"), key)
        assert caught.value.status_code == 403
        long.save.assert_not_called()
        result = await service.write(None, "work", EventEdit(title="Renamed"), key)
        assert result["notes_read_only"] and result["notes"] == "x" * 8000
        saved = Calendar.from_ical(long.save.call_args.kwargs["raw_data"]).walk("VEVENT")[0]
        assert saved["DESCRIPTION"] == "x" * 8001 and saved["SUMMARY"] == "Renamed"
        await service.close()

    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["google", "outlook"])
def test_lost_create_response_retries_same_upstream_operation(kind):
    service, state = calendar(kind)
    draft = NewEvent(source_id="work", operation_id=uuid4(), title="Meeting", all_day=True,
                     start="2026-12-10", end="2026-12-11")
    events, posts, reads = {}, [], []

    def upstream(request):
        if request.method == "GET":
            identifier = request.url.path.rsplit("/", 1)[-1]
            reads.append(identifier)
            return httpx.Response(200, json=events[identifier])
        payload = json.loads(request.content)
        posts.append(payload)
        key = payload["id" if kind == "google" else "transactionId"]
        if key in events:
            return httpx.Response(409) if kind == "google" else httpx.Response(201, json=events[key])
        events[key] = {**payload, "id": key if kind == "google" else "graph-id"}
        raise httpx.ReadTimeout("response lost", request=request)

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with pytest.raises(HTTPException) as caught:
                await service.write(client, "work", draft)
            assert caught.value.status_code == 502 and len(events) == 1
            saved = await service.write(client, "work", draft)
            assert len(events) == len(state.events) == 1
            assert len(posts) == 2 and posts[0] == posts[1] and "operation_id" not in posts[0]
            key, = events
            assert saved["id"] == event_key(events[key]["id"])
            if kind == "google":
                assert key == key.lower() and b32hexdecode(key.upper() + "======") == draft.operation_id.bytes
                assert reads == [key]
            else:
                assert key == str(draft.operation_id) and reads == []
            await service.close()

    asyncio.run(verify())
