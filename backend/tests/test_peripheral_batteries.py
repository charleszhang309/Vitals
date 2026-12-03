import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import native_inventory, peripheral_hid, peripherals_windows
from backend.agents import AgentRegistry, Heartbeat
from backend.inventory_models import Peripheral, live_peripherals
from backend.peripherals_windows import BluetoothEndpoint, pnp_sample
from backend.peripheral_queries import (
    Hidpp, logitech_battery, razer_dock_payload, razer_frame, razer_value, rog_frame, rog_level, rog_pairs, read_receiver,
)


NOW = datetime.now(timezone.utc)
ADDRESS = "123456789abc"


def test_pnp_battery_needs_a_current_connection_and_filters_non_peripherals():
    instance = f"bthenum\\dev_{ADDRESS}"
    assert pnp_sample({}, instance, "Old phone", 80) is None
    endpoints = {ADDRESS: BluetoothEndpoint("Phone", major=2)}
    assert pnp_sample(endpoints, instance, "Phone", 80) is None
    assert pnp_sample(endpoints, instance, "Phone", 80, include_phones=True)["battery"] == 80
    endpoints[ADDRESS] = BluetoothEndpoint("Computer", major=1)
    assert pnp_sample(endpoints, instance, "Computer", 80, include_phones=True) is None
    endpoints[ADDRESS] = BluetoothEndpoint("Headphones", major=4)
    assert pnp_sample(endpoints, instance, "Hands-Free AG Audio", 80) is None
    sample = pnp_sample(endpoints, instance, "Headphones", 80)
    assert sample["connected"] is True and sample["last_seen"] >= NOW


def test_ble_endpoint_unboxes_connected_address_and_category():
    system = pytest.importorskip("winrt.system")
    from backend.peripherals_windows import ADDRESS as AEP_ADDRESS, CONNECTED, LE_CATEGORY, ble_endpoint

    props = {CONNECTED: system.box_boolean(True), AEP_ADDRESS: system.box_string("12:34:56:78:9A:BC"),
             LE_CATEGORY: system.box_uint16(1)}
    info = SimpleNamespace(name="Device", properties=props)
    address, endpoint = ble_endpoint(info)
    assert address == ADDRESS and endpoint.category == 1
    assert not endpoint.visible(include_phones=False)
    props[CONNECTED] = system.box_boolean(False)
    assert ble_endpoint(info) is None


def test_stale_and_explicitly_disconnected_samples_are_hidden():
    fields = {"id": "device", "name": "Device", "kind": "mouse", "battery": 70,
              "charging": False, "parts": None, "source": "bluetooth", "updated_at": NOW}
    current = Peripheral(**fields)
    old = Peripheral(**fields, last_seen=NOW - timedelta(minutes=11))
    offline = Peripheral(**fields, connected=False)
    assert list(live_peripherals([current, old, offline], NOW)) == [current]
    assert current.last_seen == NOW


def test_windows_poll_budgets_one_round_per_minute_and_drops_previous_rows(monkeypatch):
    clock = [100]
    monkeypatch.setattr(native_inventory, "monotonic", lambda: clock[0])
    inventory = native_inventory.NativeInventory("windows", AgentRegistry(), vendor_hid=False, include_phones=True)
    device = pnp_sample({ADDRESS: BluetoothEndpoint("Mouse", major=5)}, f"bthenum\\dev_{ADDRESS}", "Mouse", 80)
    inventory.native = Mock()
    inventory.native.peripherals.side_effect = [[device], []]

    async def check():
        assert (await inventory.peripherals("hub")).devices[0].connected
        clock[0] += 59
        assert (await inventory.peripherals("hub")).devices[0].battery == 80
        inventory.native.peripherals.assert_called_once_with(False, True)
        clock[0] += 1
        assert (await inventory.peripherals("hub")).devices == []
        assert inventory.native.peripherals.call_count == 2

    asyncio.run(check())


@pytest.mark.parametrize("disconnect", ["unplug", "expire"])
def test_vendor_receiver_sleep_wake_and_retention(monkeypatch, disconnect):
    elapsed = 0
    receiver = peripheral_hid.Interface(
        "hid#receiver#instance&col02", 0x046D, 0xC54D, 0, 0xFF00, 2, "LIGHTSPEED", 20, 20, 0,
    )
    plugged = True

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW + timedelta(seconds=elapsed)

    def interfaces(present):
        if plugged:
            present.add(receiver.path)
            yield receiver

    read = Mock(side_effect=[[("slot-1", "PRO X2 SUPERSTRIKE", "mouse", 95, True, "logitech")], TimeoutError(),
                             [("slot-1", "PRO X2 SUPERSTRIKE", "mouse", 92, False, "logitech")],
                             *[TimeoutError() for _ in range(3)]])

    async def bluetooth(_):
        return []

    monkeypatch.setattr(native_inventory, "monotonic", lambda: elapsed)
    monkeypatch.setattr("backend.inventory_models.datetime", Clock)
    monkeypatch.setattr(peripherals_windows, "datetime", Clock)
    monkeypatch.setattr(peripherals_windows, "bluetooth_rows", bluetooth)
    monkeypatch.setattr(peripheral_hid, "interfaces", interfaces)
    monkeypatch.setattr(peripheral_hid, "logitech", read)
    monkeypatch.setattr(peripheral_hid, "_failed", set())
    inventory = native_inventory.NativeInventory("windows", AgentRegistry())

    async def check():
        nonlocal elapsed, plugged
        awake = (await inventory.peripherals("hub")).devices[0]
        assert awake.battery == 95 and awake.charging and not awake.asleep
        elapsed = 60
        asleep = (await inventory.peripherals("hub")).devices[0]
        assert asleep.model_dump() == {**awake.model_dump(), "asleep": True}
        assert (await inventory.peripherals("hub")).devices == [asleep]
        assert read.call_count == 2
        elapsed = 120
        fresh = (await inventory.peripherals("hub")).devices[0]
        assert (fresh.id, fresh.battery, fresh.charging, fresh.asleep) == (awake.id, 92, False, False)
        assert fresh.updated_at == NOW + timedelta(seconds=elapsed)
        elapsed = 180
        assert (await inventory.peripherals("hub")).devices[0].asleep
        if disconnect == "unplug":
            elapsed = 240
            plugged = False
        else:
            elapsed = 120 + 3599
            assert (await inventory.peripherals("hub")).devices[0].asleep
            elapsed += 1  # Expire even between polls.
        assert (await inventory.peripherals("hub")).devices == []
        assert read.call_count == (4 if disconnect == "unplug" else 5)

    asyncio.run(check())


def test_fresh_peripherals_get_capacity_before_sleeping_rows(monkeypatch):
    cache = {}
    sleepy_mouse = ("receiver", ("slot-1", "A sleeping mouse", "mouse", 95, True, "logitech"), False)
    readings = iter([[sleepy_mouse], []])

    def reports(present):
        present.add("receiver")
        yield from next(readings)

    fresh = []

    async def bluetooth(_):
        return fresh

    monkeypatch.setattr(peripheral_hid, "battery_reports", reports)
    monkeypatch.setattr(peripherals_windows, "bluetooth_rows", bluetooth)
    assert len(peripherals_windows.collect(vendor_batteries=cache)) == 1

    names = [f"B keyboard {index:02}" for index in range(15)] + ["Z low battery mouse"]
    fresh.extend(peripherals_windows.row(name, name, 9 if name.startswith("Z") else 80, "bluetooth")
                 for name in reversed(names))
    devices = peripherals_windows.collect(vendor_batteries=cache)
    assert [row["name"] for row in devices] == names
    assert devices[-1]["battery"] == 9 and not devices[-1].get("asleep")


def test_repaired_razer_dock_evicts_the_old_mouse_but_keeps_other_receivers(monkeypatch):
    dock = peripheral_hid.Interface(
        "hid#dock&col03", 0x1532, peripheral_hid.queries.RAZER_DOCK, 3, 0x000C, 1, "Dock", 0, 0, 91,
    )
    receiver = peripheral_hid.Interface(
        "hid#receiver&col02", 0x046D, 0xC54D, 0, 0xFF00, 2, "LIGHTSPEED", 20, 20, 0,
    )

    def interfaces(present):
        present.update([dock.path, receiver.path])
        return [dock, receiver]

    def dock_sample(serial):
        return [(f"{dock.key}:00e3:{serial}", "Basilisk", "mouse", 70, None, "razer")]

    slot_one = ("slot-1", "First mouse", "mouse", 50, None, "logitech")
    slot_two = ("slot-2", "Second mouse", "mouse", 60, None, "logitech")
    monkeypatch.setattr(peripheral_hid, "interfaces", interfaces)
    monkeypatch.setattr(peripheral_hid, "razer_dock", Mock(
        side_effect=[dock_sample("old"), TimeoutError(), dock_sample("new")]))
    monkeypatch.setattr(peripheral_hid, "logitech", Mock(side_effect=[[slot_one], TimeoutError(), [slot_two]]))
    monkeypatch.setattr(peripheral_hid, "_failed", set())

    async def bluetooth(_):
        return []

    monkeypatch.setattr(peripherals_windows, "bluetooth_rows", bluetooth)
    cache = {}
    original = peripherals_windows.collect(vendor_batteries=cache)
    assert [row["name"] for row in original] == ["Basilisk", "First mouse"]
    assert all(row["asleep"] for row in peripherals_windows.collect(vendor_batteries=cache))
    repaired = peripherals_windows.collect(vendor_batteries=cache)
    assert [row["name"] for row in repaired] == ["Basilisk", "First mouse", "Second mouse"]
    assert repaired[0]["id"] != original[0]["id"] and original[0]["id"] not in cache
    assert not repaired[0].get("asleep") and repaired[1]["asleep"] and not repaired[2].get("asleep")


def test_agent_peripheral_snapshot_keeps_its_existing_shape():
    row = {"id": "mouse", "name": "Mouse", "kind": "mouse", "battery": 70, "charging": False,
           "parts": None, "source": "apple", "updated_at": NOW}
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=NOW, peripherals=[row])
    assert "asleep" not in heartbeat.model_dump(mode="json")["peripherals"][0]


def test_queries_reject_other_operations_before_transport():
    def unexpected(*args):
        pytest.fail("A non-query reached the transport")

    with pytest.raises(ValueError):
        razer_frame(0x07, 0x01)
    with pytest.raises(ValueError):
        razer_frame(0, 0xBF)
    with pytest.raises(ValueError):
        razer_frame(7, 0x84, dock=True)
    with pytest.raises(ValueError):
        rog_frame("lighting")
    with pytest.raises(ValueError):
        Hidpp(unexpected, 1).feature(0x2201, 1)
    with pytest.raises(ValueError):
        Hidpp(unexpected, 1).feature(0x1004, 2)


@pytest.mark.parametrize("feature,reply,result", [
    (0x1004, "53 04 00 00", (83, False)),
    (0x1000, "45 28 01", (69, True)),
    (0x1001, "0f 27 80", (None, True)),
    (0x1001, "0f 27 81", (None, False)),
    (0x1004, "00 04 00 00", (None, False)),
    (0x1000, "00 00 01", (None, True)),
])
def test_decode_hidpp_battery(feature, reply, result):
    assert logitech_battery(feature, bytes.fromhex(reply)) == result


def test_hidpp_prefers_a_reported_percentage_over_a_battery_bucket():
    hidpp = Hidpp(Mock(), 1)
    hidpp.feature = Mock(side_effect=[b"\0\x04\0\0", b"\x0f\x01", b"\x30\x20\0", b"\x0a",
                                      b"Test ", b"Mouse", b"\x03"])
    assert hidpp.sample() == ("Test Mouse", "mouse", 48, False)
    assert logitech_battery(0x1004, b"\0\x01\0\0", has_gauge=True) == (0, False)


def test_razer_and_rog_reply_frames():
    # Viper V4 Pro power GET response shape from OpenRazer #2760.
    data = bytearray(razer_frame(0x07, 0x80))
    data[1], data[10] = 2, 0xAB
    data[89] ^= 0xAB
    assert razer_value(bytes(data), 0x80) == 0xAB
    data[1] = 4
    assert razer_value(bytes(data), 0x80) is None
    # Recorded Harpe II Ace OMNI-style response, see HaloBattery protocol docs.
    assert rog_level(bytes.fromhex("03 12 07 00 00 35 02 14 fd 0e 00").ljust(64, b"\0"), "mouse") == (53, False)
    # The USB receiver on the test PC identified the Azoth Extreme SE as 0x1CF1.
    paired = bytes.fromhex("01 a0 00 01 00 f1 1c 02 04").ljust(64, b"\0")
    assert tuple(rog_pairs(paired)) == (0x1CF1,)
    assert rog_level(bytes.fromhex("02 12 01 00 00 00 5c 00 00 00").ljust(64, b"\0"), "keyboard") == (92, False)


def test_rog_does_not_query_unverified_paired_models(monkeypatch):
    port = Mock()
    port.packet.return_value = bytes.fromhex("01 a0 00 01 00 06 1b 02 04").ljust(64, b"\0")
    monkeypatch.setattr(peripheral_hid, "connect", lambda _interface: nullcontext(port))
    assert peripheral_hid.rog_omni({0xFF02: object(), 0xFF00: object()}) == []
    assert port.packet.call_count == 1


def test_hidpp_routes_name_type_and_battery_to_the_same_online_slot():
    replies = iter([b"\x04\x02\xA7", b"\x0B\0\0", b"\x53\x04\0\0",
                    b"\x05\0\0", b"\x09", b"G502 PLUS", b"\x03"])
    operations = []

    def exchange(frame, matches):
        assert frame[:2] == b"\x11\x02"
        operations.append((frame[2], frame[3] >> 4, frame[4:6]))
        response = (frame[:4] + next(replies)).ljust(20, b"\0")
        assert matches(response)
        assert not matches(response[:1] + b"\x04" + response[2:])
        return response

    hidpp = Hidpp(exchange, 2)
    assert hidpp.is_active()
    assert hidpp.sample() == ("G502 PLUS", "mouse", 83, False)
    assert operations == [(0, 1, b"\0\0"), (0, 0, b"\x10\x04"), (11, 1, b"\0\0"),
                          (0, 0, b"\0\x05"), (5, 0, b"\0\0"), (5, 1, b"\0\0"), (5, 2, b"\0\0")]


def dock_reply(group, command, payload):
    data = bytearray(razer_frame(group, command, dock=True))
    data[1] = 2
    data[9:9 + len(payload)] = payload
    for value in payload:
        data[89] ^= value
    data[85] = 0x55  # RGB traffic in the unused shared buffer.
    return bytes(data)


@pytest.mark.parametrize("changed_unit", [False, True])
def test_dock_reports_basilisk_only_while_the_same_unit_is_connected(monkeypatch, changed_unit):
    # Public TaskBarWidget capture, with a synthetic serial in place of the private one.
    paired = dock_reply(0, 0xBF, bytes.fromhex("02 01 00 e3 00 ff ff").ljust(31, b"\0"))
    serial = dock_reply(0, 0x82, b"SYNTHETICSN0015")
    final_serial = dock_reply(0, 0x82, b"SYNTHETICSN0016") if changed_unit else serial
    battery = dock_reply(7, 0x80, bytes.fromhex("00 94"))
    port = Mock()
    replies = iter([paired, serial, battery, paired, final_serial])

    def exchange(frame, matches):
        reply = next(replies)
        assert reply[6:9] == frame[6:9] and matches(reply)
        corrupted = bytearray(reply)
        corrupted[10] ^= 1
        assert not matches(corrupted)
        return reply

    port.feature.side_effect = exchange
    monkeypatch.setattr(peripheral_hid, "connect", lambda _interface: nullcontext(port))
    interface = SimpleNamespace(key="dock", serial="DOCKSERIAL12345")
    if changed_unit:
        with pytest.raises(TimeoutError):
            peripheral_hid.razer_dock(interface)
    else:
        _, name, kind, level, charging, vendor = peripheral_hid.razer_dock(interface)[0]
        assert (name, kind, level, charging, vendor) == ("Razer Basilisk V4 Pro", "mouse", 58, None, "razer")
    assert port.feature.call_count == 5


def test_dock_crc_still_validates_meaningful_data():
    data = bytearray(dock_reply(0, 0x82, b"SYNTHETICSN0015"))
    data[26] = 0xFF  # RGB within the legacy declared size, after the 15 serial bytes.
    assert razer_dock_payload(data, 0, 0x82) == b"SYNTHETICSN0015"
    data[20] ^= 1
    assert razer_dock_payload(data, 0, 0x82) is None


def test_razer_viper_keeps_valid_battery_if_charge_status_times_out(monkeypatch):
    port = Mock()
    level = bytearray(razer_frame(7, 0x80))
    level[1], level[10] = 2, 160
    level[89] ^= 160
    port.feature.side_effect = [bytes(level), TimeoutError()]
    monkeypatch.setattr(peripheral_hid, "connect", lambda _interface: nullcontext(port))
    assert peripheral_hid.razer_viper(SimpleNamespace(key="viper"))[0][3:5] == (63, None)


def test_razer_transport_waits_through_unrelated_terminal_response(monkeypatch):
    port = object.__new__(peripheral_hid.Exchange)
    port.kernel = SimpleNamespace(DeviceIoControl=object())
    port.interface = SimpleNamespace(feature_size=91)
    frame = razer_frame(7, 0x80)
    unrelated = bytearray(razer_frame(7, 0x84))
    unrelated[1] = 4
    reply = bytearray(frame)
    reply[1], reply[10] = 2, 160
    reply[89] ^= 160
    replies = iter([bytes(unrelated), bytes(reply)])

    def ioctl(_deadline, _function, code, buffer, _nbytes, _result, _size):
        if code == peripheral_hid.GET_FEATURE:
            buffer.raw = next(replies)

    port._io = ioctl
    monkeypatch.setattr(peripheral_hid, "sleep", lambda _: None)
    assert port.feature(frame, lambda value: razer_value(value, 0x80) is not None) == bytes(reply)


def test_razer_transport_resends_only_the_same_query_after_rgb_takes_the_buffer(monkeypatch):
    port = object.__new__(peripheral_hid.Exchange)
    port.kernel = SimpleNamespace(DeviceIoControl=object())
    port.interface = SimpleNamespace(feature_size=91)
    frame = razer_frame(7, 0x80, dock=True)
    clock = [0.0]
    sent = []

    def ioctl(_deadline, _function, code, buffer, _nbytes, _result, _size):
        if code == peripheral_hid.SET_FEATURE:
            sent.append(buffer.raw)
        else:
            buffer.raw = b"\0\x02\xf8\0\0\0\x1d\x0f\x03".ljust(91, b"\0")
            if len(sent) == 2:
                buffer.raw = dock_reply(7, 0x80, b"\0\x94")

    port._io = ioctl
    monkeypatch.setattr(peripheral_hid, "monotonic", lambda: clock[0])
    monkeypatch.setattr(peripheral_hid, "sleep", lambda duration: clock.__setitem__(0, clock[0] + duration))
    assert port.feature(frame, lambda value: razer_dock_payload(value, 7, 0x80)) == dock_reply(7, 0x80, b"\0\x94")
    assert sent == [frame, frame]


@pytest.mark.parametrize("error", [PermissionError("locked"), TimeoutError("timed out")])
def test_receiver_failure_is_skipped_and_logged_once(error, caplog):
    caplog.set_level("INFO")
    reported = set()

    def fail():
        raise error

    assert read_receiver("receiver", fail, reported) == []
    assert read_receiver("receiver", fail, reported) == []
    assert len(caplog.records) == 1
