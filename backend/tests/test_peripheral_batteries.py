import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import native_inventory
from backend.agents import AgentRegistry
from backend.inventory_models import Peripheral, live_peripherals
from backend.peripherals_windows import BluetoothEndpoint, pnp_sample
from backend.peripheral_queries import (
    Hidpp, logitech_battery, razer_frame, razer_value, rog_frame, rog_level, rog_pairs, read_receiver,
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


def test_queries_reject_other_operations_before_transport():
    def unexpected(*args):
        pytest.fail("A non-query reached the transport")

    with pytest.raises(ValueError):
        razer_frame(0x07, 0x01)
    with pytest.raises(ValueError):
        rog_frame("lighting")
    with pytest.raises(ValueError):
        Hidpp(unexpected, 1).feature(0x2201, 1)
    with pytest.raises(ValueError):
        Hidpp(unexpected, 1).feature(0x1004, 2)


@pytest.mark.parametrize("feature,reply,result", [
    (0x1004, "53 04 00 00", (83, False)),
    (0x1000, "45 28 01", (69, True)),
    (0x1001, "0f 27 80", (62, True)),
])
def test_decode_hidpp_battery(feature, reply, result):
    assert logitech_battery(feature, bytes.fromhex(reply)) == result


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
    assert rog_level(bytes.fromhex("02 12 01 00 00 00 5c 00 00 00").ljust(64, b"\0"), "keyboard", 6) == (92, False)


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


@pytest.mark.parametrize("error", [PermissionError("locked"), TimeoutError("timed out")])
def test_receiver_failure_is_skipped_and_logged_once(error, caplog):
    caplog.set_level("INFO")
    reported = set()

    def fail():
        raise error

    assert read_receiver("receiver", fail, reported) == []
    assert read_receiver("receiver", fail, reported) == []
    assert len(caplog.records) == 1
