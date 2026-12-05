from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from backend.life import LifeStore
from backend.reminders import RemindersSync, sync_reminders
from backend.scratchpad import Scratchpad
from mac_agent.reminders import sync_once


@pytest.mark.parametrize("older", [True, False])
def test_unmapped_restored_row_requires_its_own_ack(tmp_path, older):
    life = LifeStore(Scratchpad(tmp_path).connect, ZoneInfo("UTC"))
    life.initialize()
    life.add_task("todos", "Restored")
    with life.connect() as db:
        db.execute("UPDATE todos SET updated_at='2026-01-02T00:00:00.000000+00:00'")
    ack = dict(local_id=1, external_id="original", updated_at=f"2026-01-0{1 if older else 3}T00:00:00Z")
    result = sync_reminders(life, RemindersSync(acknowledgements=[ack]))
    assert result["conflicts"][0]["reason"] == "unverified_revision"
    assert [(c["action"], c["external_id"]) for c in result["changes"]] == [("create", None)]


@pytest.mark.parametrize("legacy_journal", [False, True])
def test_stale_ack_keeps_live_reminder_and_owner_through_next_scan(tmp_path, legacy_journal):
    life = LifeStore(Scratchpad(tmp_path).connect, ZoneInfo("UTC"))
    life.initialize()
    config = SimpleNamespace(server_url="https://hub.example.test")
    scope = sha256(f"{config.server_url}\nwork".encode()).hexdigest()[:20]
    key = f"vitals-{scope}-1"
    other = "other-list"
    stamp = "2026-01-01T00:00:00.000000+00:00"
    for title, marker in [("Other", other), ("Owner", key)]:
        row = life.add_task("todos", title)
        with life.connect() as db:
            db.execute("""UPDATE todos SET external_source='apple_reminders',external_id=?,
                       updated_at=?,reminders_synced_at=? WHERE id=?""", (marker, stamp, stamp, row["id"]))
    apple = {key: dict(title="Owner edit", done=False, updated_at="2026-01-03T00:00:00Z")}
    ack = dict(local_id=1, external_id=key, updated_at=stamp)
    state = dict(seen={key: dict(title="Owner", done=False, updated_at=stamp)},
                 items={}, acks={"1": ack}, pending=[])
    if legacy_journal:
        state.update(detached={key: "replacement"}, items={key: dict(external_id=key, updated_at=stamp, deleted=True)})
    journal = tmp_path / f"reminders-{scope}.json"
    journal.write_text(json.dumps(state))
    apple_list, client = Mock(), Mock()
    apple_list.snapshot.return_value = ("work", apple)

    def post(path, *, json):
        reply = sync_reminders(life, RemindersSync(**json))
        response = Mock()
        response.json.return_value = reply
        return response

    client.post.side_effect = post
    for _ in range(2):
        sync_once(client, config, tmp_path, apple_list)
    apple_list.apply.assert_not_called()
    with life.connect() as db:
        assert [tuple(row) for row in db.execute("SELECT title,external_id,deleted FROM todos ORDER BY id")] == [
            ("Other", other, 0), ("Owner edit", key, 0)]
    assert json.loads(journal.read_text())["acks"] == {}


def test_two_lists_losing_create_remains_local_through_edits(tmp_path):
    life = LifeStore(Scratchpad(tmp_path).connect, ZoneInfo("UTC"))
    life.initialize()
    life.add_task("todos", "Original")
    change, = sync_reminders(life, RemindersSync())["changes"]
    winner = "vitals-" + "a" * 20 + "-1"
    loser = "vitals-" + "b" * 20 + "-1-" + "e" * 32
    for key in (winner, loser):
        sync_reminders(life, RemindersSync(acknowledgements=[
            dict(local_id=1, external_id=key, updated_at=change["updated_at"])]))
    sync_reminders(life, RemindersSync(items=[
        dict(external_id=loser, title="Second list edit", updated_at=change["updated_at"])]))
    with life.connect() as db:
        assert [tuple(row) for row in db.execute("SELECT title,external_id,deleted FROM todos")] == [
            ("Original", winner, 0)]


def test_replayed_owner_update_never_turns_into_a_mac_deletion(tmp_path):
    config = SimpleNamespace(server_url="https://hub.example.test")
    scope = sha256(f"{config.server_url}\nwork".encode()).hexdigest()[:20]
    old = dict(title="Before", done=False, updated_at="2026-01-01T00:00:00Z")
    apple = {"owned": old.copy()}
    ack = dict(local_id=1, external_id="owned", updated_at=old["updated_at"])
    state = dict(seen={"owned": old}, items={}, acks={"1": ack}, pending=[])
    journal = tmp_path / f"reminders-{scope}.json"
    journal.write_text(json.dumps(state))
    update = dict(action="update", local_id=2, external_id="owned", title="After", done=False,
                  deleted=False, updated_at="2026-01-02T00:00:00Z")
    client, reminders = Mock(), Mock()
    client.post.return_value.json.side_effect = [
        {"has_more": False, "changes": [update], "conflicts": [{**ack, "reason": "stale_ack"}]},
        {"has_more": False, "changes": []}, {"has_more": False, "changes": []}]
    reminders.snapshot.return_value = ("work", apple)

    def apply(list_id, key, desired, expected):
        assert list_id == "work" and key == "owned" and expected == old
        apple[key] = {**desired, "updated_at": update["updated_at"]}
        return True

    reminders.apply.side_effect = apply
    sync_once(client, config, tmp_path, reminders)
    sync_once(client, config, tmp_path, reminders)
    assert reminders.apply.call_count == 1
    assert [call.kwargs["json"]["items"] for call in client.post.call_args_list] == [[], [], []]
    assert "owned" in json.loads(journal.read_text())["seen"]
