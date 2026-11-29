from hashlib import sha256
from io import BytesIO
from pathlib import Path
import plistlib
from unittest.mock import Mock

from PIL import Image
import pytest

from mac_agent import native_inventory as inventory


def make_app(root, file_name, bundle_id, **info):
    app = root / (file_name + ".app")
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id, **info}))
    return app


def test_scan_uses_bundle_metadata_and_skips_nested_helpers_and_invalid_ids(tmp_path, monkeypatch):
    system, personal = tmp_path / "system", tmp_path / "personal"
    parent = make_app(system, "Second", "org.example.second", CFBundleDisplayName="Beta")
    make_app(parent / "Contents", "Hidden", "org.example.hidden")
    make_app(system / "Utilities" / "Vendor 2.0", "First", "org.example.first", CFBundleName="Alpha")
    make_app(personal, "Duplicate", "Org.Example.Second")
    make_app(personal, "Invalid", "-b")
    monkeypatch.setattr(inventory, "running_bundle_ids", lambda: {"org.example.second"})

    apps = inventory.scan_apps((system, personal))
    assert [(app.name, app.running) for app in apps] == [("Alpha", False), ("Beta", True)]
    assert apps[1].path == parent
    assert apps[1].id == sha256(b"org.example.second").hexdigest()


def test_scan_caps_sorted_results_at_five_hundred(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "running_bundle_ids", set)
    for index in range(500, -1, -1):
        make_app(tmp_path, f"App {index:03}", f"org.example.app-{index}")

    apps = inventory.scan_apps((tmp_path,))
    assert len(apps) == 500
    assert apps[0].name == "App 000"
    assert apps[-1].name == "App 499"


def test_catalog_and_icon_use_opaque_ids_and_size_limited_png(tmp_path, monkeypatch):
    source = Image.effect_noise((384, 384), 100).convert("RGB")
    app = make_app(tmp_path, "App", "org.example.app")
    monkeypatch.setattr(inventory, "running_bundle_ids", set)
    monkeypatch.setattr(inventory, "application_roots", lambda: (tmp_path,))
    monkeypatch.setattr(inventory, "icon_source", lambda path: source if path == app else None)

    app_id = sha256(b"org.example.app").hexdigest()
    assert inventory.list_apps() == [{"id": app_id, "name": "App", "running": False}]
    icon = inventory.icon_for_app_id(app_id)
    assert 0 < len(icon) <= 65536
    with Image.open(BytesIO(icon)) as image:
        assert (image.format, image.size) == ("PNG", (256, 256))
    assert inventory.icon_for_app_id("org.example.app") is None


def test_launch_only_uses_the_installed_bundle_identifier(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "running_bundle_ids", set)
    monkeypatch.setattr(inventory, "application_roots", lambda: (tmp_path,))
    make_app(tmp_path, "App", "org.example.app")
    native = Mock()
    monkeypatch.setattr(inventory, "native", native)

    inventory.launch_app(sha256(b"org.example.app").hexdigest())
    native.assert_called_once_with("/usr/bin/open", "-b", "org.example.app")
    for app_id in ("org.example.app", sha256(b"org.example.absent").hexdigest()):
        with pytest.raises(inventory.UnknownApp):
            inventory.launch_app(app_id)
    assert native.call_count == 1


def test_open_folder_resolves_mac_movies_and_configured_custom_id(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    movies = tmp_path / "Movies"
    movies.mkdir()
    native = Mock()
    monkeypatch.setattr(inventory, "native", native)

    inventory.open_folder("videos")
    inventory.open_folder("custom:project-work", {"project-work": movies})
    assert [call.args for call in native.call_args_list] == [("/usr/bin/open", str(movies))] * 2
    for folder in ("../Movies", str(movies), "custom:unknown", "custom:project/../Movies", "downloads"):
        with pytest.raises(ValueError):
            inventory.open_folder(folder)
    assert native.call_count == 2
