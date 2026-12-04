"""Read installed macOS apps and resolve Deck IDs to local launch targets."""

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from itertools import islice
import json
import logging
import os
from pathlib import Path
import plistlib
import re
from stat import S_ISDIR
import subprocess
import sys
from threading import Lock
from xml.parsers.expat import ExpatError


from .native import NativeCommandError, javascript, native


logger = logging.getLogger(__name__)
MAX_APPS = 500
MAX_ICON_BYTES = 64 * 1024
ICON_SIZE = 256
MAX_PLIST_BYTES = 1024 * 1024
MAX_SCAN_DIRECTORIES = 4096
MAX_BUNDLES = 4096
APP_ID = re.compile(r"[a-z0-9]{8,64}")
BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}")
CUSTOM_FOLDER_ID = re.compile(r"custom:([a-z0-9][a-z0-9_-]{0,47})")
FOLDERS = {
    "desktop": "Desktop",
    "downloads": "Downloads",
    "documents": "Documents",
    "pictures": "Pictures",
    "music": "Music",
    "videos": "Movies",
    "home": "",
}


class UnknownApp(KeyError):
    pass


@dataclass(frozen=True)
class InstalledApp:
    id: str
    name: str
    running: bool
    bundle_id: str
    path: Path

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "running": self.running,
                "foreground_id": self.bundle_id if len(self.bundle_id) <= 128 else None}


_apps_by_id: dict[str, InstalledApp] = {}
_apps_lock = Lock()


def application_roots() -> tuple[Path, ...]:
    return (Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications")


def apps_available() -> bool:
    return sys.platform == "darwin" and any(os.access(root, os.R_OK | os.X_OK) for root in application_roots())


def running_bundle_ids() -> set[str]:
    try:
        from AppKit import NSWorkspace
        from objc import autorelease_pool
    except ImportError:
        try:
            ids = json.loads(javascript("""
                ObjC.import("AppKit");
                JSON.stringify(ObjC.deepUnwrap(
                    $.NSWorkspace.sharedWorkspace.runningApplications.js.map(app => app.bundleIdentifier)
                ));
            """))
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return set()
    else:
        with autorelease_pool():
            ids = [app.bundleIdentifier() for app in NSWorkspace.sharedWorkspace().runningApplications()]
    return {id_.casefold() for id_ in ids if isinstance(id_, str)}


def bundle_paths(root: Path):
    # Include Utilities and vendor directories without entering app bundles or following links.
    for directory, names, _ in islice(os.walk(root), MAX_SCAN_DIRECTORIES):
        depth = len(Path(directory).relative_to(root).parts)
        folders = []
        for name in sorted(names, key=lambda value: (value.casefold(), value)):
            path = Path(directory) / name
            if name.startswith(".") or path.is_symlink():
                continue
            if path.suffix.lower() == ".app":
                yield path
            elif depth < 3:
                folders.append(name)
        names[:] = folders


def read_info(app: Path) -> dict:
    path = app / "Contents" / "Info.plist"
    try:
        if path.is_file():
            with path.open("rb") as file:
                contents = file.read(MAX_PLIST_BYTES + 1)
            if len(contents) <= MAX_PLIST_BYTES:
                info = plistlib.loads(contents)
                if isinstance(info, dict):
                    return info
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, plistlib.InvalidFileException, ExpatError):
        pass
    return {}


def scan_apps(roots: tuple[Path, ...] | None = None) -> tuple[InstalledApp, ...]:
    running = running_bundle_ids()
    apps = {}
    for root in application_roots() if roots is None else roots:
        for path in islice(bundle_paths(root), MAX_BUNDLES):
            info = read_info(path)
            bundle_id = info.get("CFBundleIdentifier")
            if not isinstance(bundle_id, str) or not BUNDLE_ID.fullmatch(bundle_id):
                continue
            key = bundle_id.casefold()
            if key in apps:
                continue
            names = (info.get("CFBundleDisplayName"), info.get("CFBundleName"), path.stem)
            name = next((value.strip()[:200] for value in names if isinstance(value, str) and value.strip()), bundle_id)
            apps[key] = InstalledApp(sha256(key.encode("ascii")).hexdigest(), name, key in running, bundle_id, path)
    return tuple(sorted(apps.values(), key=lambda app: (app.name.casefold(), app.id))[:MAX_APPS])


def icon_source(path: Path) -> "Image.Image | None":
    from PIL import Image

    try:
        from AppKit import (NSBitmapImageRep, NSBitmapImageFileTypePNG, NSCompositingOperationCopy, NSDeviceRGBColorSpace,
                            NSGraphicsContext, NSMakeRect, NSWorkspace, NSZeroRect)
        from objc import autorelease_pool
    except ImportError:
        info = read_info(path)
        for name in (info.get("CFBundleIconFile"), info.get("CFBundleIconName"), "AppIcon"):
            if isinstance(name, str) and name and "/" not in name and name not in {".", ".."}:
                resource = path / "Contents" / "Resources" / name
                if not resource.suffix:
                    resource = resource.with_suffix(".icns")
                if resource.is_file():
                    with Image.open(resource, formats=["ICNS", "PNG"]) as image:
                        if max(image.size) <= 2048:
                            return image.convert("RGBA")
        return None

    if not path.is_dir():
        return None
    with autorelease_pool():
        icon = NSWorkspace.sharedWorkspace().iconForFile_(str(path))
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, ICON_SIZE, ICON_SIZE, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0,
        )
        context = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
        NSGraphicsContext.saveGraphicsState()
        try:
            NSGraphicsContext.setCurrentContext_(context)
            icon.drawInRect_fromRect_operation_fraction_(
                NSMakeRect(0, 0, ICON_SIZE, ICON_SIZE), NSZeroRect, NSCompositingOperationCopy, 1.0,
            )
        finally:
            NSGraphicsContext.restoreGraphicsState()
        png = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
        if png is not None:
            with Image.open(BytesIO(bytes(png))) as image:
                return image.convert("RGBA")
    return None


def render_app_icon(app: InstalledApp) -> bytes | None:
    from PIL import Image, ImageOps

    try:
        image = icon_source(app.path)
        if image is None:
            return None
        with image:
            image = ImageOps.pad(image.convert("RGBA"), (ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)
        with BytesIO() as output:
            image.save(output, "PNG")
            if output.tell() <= MAX_ICON_BYTES:
                return output.getvalue()
            for colors in (256, 128):
                output.seek(0)
                output.truncate()
                image.quantize(colors=colors).save(output, "PNG")
                if output.tell() <= MAX_ICON_BYTES:
                    return output.getvalue()
    except (OSError, ValueError, RuntimeError, Image.DecompressionBombError):
        pass
    return None


def _collect_apps():
    global _apps_by_id
    apps = {app.id: app for app in scan_apps()}
    with _apps_lock:
        _apps_by_id = apps
    return apps


def list_apps() -> list[dict]:
    return [app.public() for app in _collect_apps().values()]


def app_catalog():
    apps = _collect_apps()

    def icon(app_id):
        return render_app_icon(apps[app_id])

    return [app.public() for app in apps.values()], icon


def icon_for_app_id(app_id: str) -> bytes | None:
    with _apps_lock:
        app = _apps_by_id.get(app_id)
    return render_app_icon(app) if app is not None else None


def launch_app(app_id: str, *, check_fresh=None) -> None:
    if isinstance(app_id, str) and APP_ID.fullmatch(app_id):
        for app in scan_apps():
            if app.id == app_id:
                if check_fresh is not None:
                    check_fresh()
                native("/usr/bin/open", "-b", app.bundle_id)
                return
    raise UnknownApp("找不到该应用")


def resolve_folder(folder: str, custom_folders: Mapping[str, str | Path] | None = None) -> Path:
    if not isinstance(folder, str):
        raise ValueError("找不到该文件夹")
    kind = folder if folder in FOLDERS else "custom"
    if kind == "custom":
        match = CUSTOM_FOLDER_ID.fullmatch(folder)
        configured = custom_folders.get(match[1]) if match and custom_folders else None
        if configured is None:
            raise ValueError("找不到该文件夹")
        path = Path(configured)
        if not path.is_absolute():
            raise ValueError("文件夹不可用")
    try:
        if kind == "custom":
            path = path.resolve()
        else:
            if sys.platform == "darwin" and not os.environ.get("HOME"):
                import pwd

                home = Path(pwd.getpwuid(os.getuid()).pw_dir)
            else:
                home = Path.home()
            path = home / FOLDERS[kind]
        if not S_ISDIR(path.stat().st_mode):
            raise NotADirectoryError
    except (KeyError, OSError, RuntimeError) as exc:
        logger.warning("Folder check failed (%s): %s", kind, type(exc).__name__)
        raise ValueError("文件夹不可用" if kind == "custom" else "找不到该文件夹或无法访问") from None
    return path


def open_folder(folder: str, custom_folders: Mapping[str, str | Path] | None = None, *, check_fresh=None) -> None:
    path = resolve_folder(folder, custom_folders)
    kind = folder if folder in FOLDERS else "custom"
    if check_fresh is not None:
        check_fresh()
    try:
        native("/usr/bin/open", str(path))
    except NativeCommandError as exc:
        # open may echo the target or another local path in its diagnostics.
        stderr = exc.stderr.replace(str(path), "[folder]")
        stderr = " ".join("[redacted]" if "/" in line else line for line in stderr.splitlines())
        logger.warning("Folder open failed (%s): %s, exit code %s, stderr %.500s",
                       kind, type(exc).__name__, exc.returncode, stderr)
        raise RuntimeError("无法在 Finder 中打开该文件夹") from None
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        logger.warning("Folder open failed (%s): %s", kind, type(exc).__name__)
        raise RuntimeError("无法在 Finder 中打开该文件夹") from None
