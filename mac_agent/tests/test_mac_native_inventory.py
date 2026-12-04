from hashlib import sha256
from io import BytesIO
from pathlib import Path
import plistlib
import subprocess
import sys
from types import SimpleNamespace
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
    assert inventory.list_apps() == [{"id": app_id, "name": "App", "running": False, "foreground_id": "org.example.app"}]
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
    expired = Mock(side_effect=RuntimeError("expired"))
    with pytest.raises(RuntimeError, match="expired"):
        inventory.launch_app(sha256(b"org.example.app").hexdigest(), check_fresh=expired)
    expired.assert_called_once_with()
    for app_id in ("org.example.app", sha256(b"org.example.absent").hexdigest()):
        with pytest.raises(inventory.UnknownApp):
            inventory.launch_app(app_id)
    assert native.call_count == 1


def test_open_folder_resolves_mac_movies_and_configured_custom_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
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


@pytest.mark.parametrize(("folder", "name"), [("desktop", "Desktop"), ("downloads", "Downloads")])
@pytest.mark.parametrize("with_home", [True, False], ids=["home", "pwd"])
def test_open_builtin_folder(tmp_path, monkeypatch, folder, name, with_home):
    path = tmp_path / name
    path.mkdir()
    native = Mock()
    monkeypatch.setattr(inventory, "native", native)
    if with_home:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
    else:
        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setattr(inventory, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(inventory.os, "getuid", lambda: 123, raising=False)
        lookup = Mock(return_value=SimpleNamespace(pw_dir=str(tmp_path)))
        monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=lookup))

    inventory.open_folder(folder)

    native.assert_called_once_with("/usr/bin/open", str(path))
    if not with_home:
        lookup.assert_called_once_with(123)


def test_open_missing_folder_reports_directory_check_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    native = Mock()
    monkeypatch.setattr(inventory, "native", native)

    with pytest.raises(ValueError, match="^找不到该文件夹或无法访问$"):
        inventory.open_folder("desktop")

    native.assert_not_called()
    assert "desktop" in caplog.text and "FileNotFoundError" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_open_missing_custom_folder_reports_unavailable(tmp_path, monkeypatch):
    native = Mock()
    monkeypatch.setattr(inventory, "native", native)
    with pytest.raises(ValueError, match="^文件夹不可用$"):
        inventory.open_folder("custom:projects", {"projects": str(tmp_path / "disconnected")})
    native.assert_not_called()


def test_open_failure_reports_exit_code_and_redacted_stderr(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda args, **_: subprocess.CompletedProcess(
        args, 7, stdout="", stderr=f"  Permission denied for {folder}\n/Users/other/private\n  "))

    with pytest.raises(RuntimeError, match="^无法在 Finder 中打开该文件夹$"):
        inventory.open_folder("downloads")

    assert "downloads" in caplog.text and "NativeCommandError, exit code 7" in caplog.text
    assert "Permission denied for [folder]" in caplog.text
    assert str(tmp_path) not in caplog.text and "/Users/other/private" not in caplog.text
