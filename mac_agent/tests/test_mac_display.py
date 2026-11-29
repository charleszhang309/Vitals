import pytest

from backend.control_models import DisplayList


INTERNAL = "A94057A1-87AB-4142-9415-6C54B9BA11FB"
EXTERNAL = "1BAA42D3-6056-4F0E-BE8D-58CD89BD4399"


class DisplayServices:
    def __init__(self, initial=0.68359375):
        self.level = initial
        self.writes = []
        self.fail = False
        self.misread = False

    def read(self, display):
        return self.level

    def write(self, display, level):
        self.writes.append((display, level))
        if self.fail:
            raise RuntimeError("display unavailable")
        if self.misread and len(self.writes) == 1:
            self.level = 0.6
        else:
            self.level = level


@pytest.fixture
def builtin(monkeypatch):
    from mac_agent import mac_display

    services = DisplayServices()
    monkeypatch.setattr(mac_display, "_display_topology", lambda: ((19, INTERNAL, True),))
    monkeypatch.setattr(mac_display, "_display_services", lambda: services)
    monkeypatch.setattr(mac_display, "_ddc_tool", lambda: None)
    monkeypatch.setattr(mac_display, "_brightness", mac_display.Brightness())
    return mac_display, services


def test_display_probe_preserves_exact_internal_brightness(builtin):
    display, services = builtin
    assert display.brightness_available()
    assert display.read_brightness() == {"displays": [
        {"id": INTERNAL, "name": "内建显示器", "kind": "internal", "percent": 68},
    ]}
    assert services.writes == [(19, 0.68359375)]
    assert services.level == 0.68359375


def test_probe_mismatch_restores_original_and_withholds_capability(builtin):
    display, services = builtin
    services.misread = True
    assert not display.brightness_available()
    assert display.read_brightness() == {"displays": []}
    assert services.writes == [(19, 0.68359375), (19, 0.68359375)]
    assert services.level == 0.68359375


def test_failed_set_withdraws_live_capability(builtin):
    display, services = builtin
    assert display.brightness_available()
    services.fail = True
    with pytest.raises(RuntimeError, match="无法确认屏幕亮度"):
        display.change_brightness({"display": INTERNAL, "mode": "set", "value": 75})
    assert not display.brightness_available()


def test_internal_step_uses_current_brightness_and_returns_strict_display_list(builtin):
    display, services = builtin
    assert display.brightness_available()
    services.level = 0.91
    result = display.change_brightness({"display": INTERNAL, "mode": "step", "value": 12})
    assert services.level == 1.0
    assert DisplayList.model_validate(result).displays[0].percent == 100


@pytest.mark.parametrize("payload", [
    {"display": "bad/id", "mode": "set", "value": 50},
    {"display": INTERNAL, "mode": "set", "value": -1},
    {"display": INTERNAL, "mode": "set", "value": True},
    {"display": INTERNAL, "mode": "step", "value": 101},
    {"display": INTERNAL, "mode": "step", "value": 1, "extra": False},
])
def test_invalid_command_never_writes(builtin, payload):
    display, services = builtin
    with pytest.raises(ValueError, match="亮度"):
        display.change_brightness(payload)
    assert services.writes == []


def test_stale_display_id_is_rejected_when_panel_disappears(builtin, monkeypatch):
    display, services = builtin
    assert display.brightness_available()
    monkeypatch.setattr(display, "_display_topology", lambda: ())
    with pytest.raises(RuntimeError, match="找不到可调节亮度的显示器"):
        display.change_brightness({"display": INTERNAL, "mode": "set", "value": 75})
    assert services.writes == [(19, 0.68359375)]
    assert not display.brightness_available()


@pytest.mark.parametrize("acknowledges_write", [True, False])
def test_ddc_selects_exact_display_and_uses_native_luminance_range(monkeypatch, acknowledges_write):
    from mac_agent import mac_display

    monkeypatch.setattr(mac_display, "_display_topology", lambda: ((41, EXTERNAL, False),))
    monkeypatch.setattr(mac_display, "_ddc_tool", lambda: "/opt/homebrew/bin/m1ddc")
    monkeypatch.setattr(mac_display, "_brightness", mac_display.Brightness())
    raw = 104
    writes = []

    def m1ddc(tool, display, selector, command, attribute, *values, timeout):
        nonlocal raw
        assert (tool, display, selector, attribute) == (
            "/opt/homebrew/bin/m1ddc", "display", f"uuid={EXTERNAL}", "luminance",
        )
        if command == "max":
            return "255\n"
        if command == "get":
            return f"{raw}\n"
        writes.append(int(values[0]))
        if not acknowledges_write:
            return "DDC communication failure: I/O error\n"
        raw = int(values[0])
        return f"Writing {raw}\n"

    monkeypatch.setattr(mac_display, "native", m1ddc)
    assert mac_display.brightness_available() is acknowledges_write
    if acknowledges_write:
        assert writes == [104]
        result = mac_display.change_brightness({"display": EXTERNAL, "mode": "set", "value": 50})
        assert raw == 128
        assert DisplayList.model_validate(result).displays[0].percent == 50
    else:
        assert mac_display.read_brightness() == {"displays": []}
