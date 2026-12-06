"""Fail packaging if the Vite entry page references an absent local asset."""

from html.parser import HTMLParser
import json
import os
import re
import runpy
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit


class EntryAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attr = {"script": "src", "link": "href"}.get(tag)
        value = dict(attrs).get(attr)
        if value:
            url = urlsplit(value)
            if not url.scheme and not url.netloc and url.path:
                self.paths.append(unquote(url.path).lstrip("/"))


def verify_assets(directory):
    directory = directory.resolve()
    parser = EntryAssets()
    parser.feed((directory / "index.html").read_text(encoding="utf-8"))
    parser.close()
    if not parser.paths:
        raise ValueError("No frontend entry assets found in index.html")
    for name in parser.paths:
        asset = (directory / name).resolve()
        if not asset.is_relative_to(directory) or not asset.is_file():
            raise ValueError(f"Missing frontend entry asset: {name}")


def verify_release(root, tag):
    version = runpy.run_path(str(root / "mac_agent/version.py"))["APP_VERSION"]
    expected = tag.removeprefix("v")
    if re.fullmatch(r"\d+\.\d+", expected):
        expected += ".0"
    versions = [version]
    for directory in ("frontend", "desktop"):
        package = root / directory
        lock = json.loads((package / "package-lock.json").read_text(encoding="utf-8"))
        versions.extend([json.loads((package / "package.json").read_text(encoding="utf-8"))["version"],
                         lock["version"], lock["packages"][""]["version"]])
    native = root / "desktop/src-tauri"
    versions.append(json.loads((native / "tauri.conf.json").read_text(encoding="utf-8"))["version"])
    for filename in ("Cargo.toml", "Cargo.lock"):
        document = (native / filename).read_text(encoding="utf-8")
        versions.append(re.search(r'(?m)^name = "vitals-desktop"\nversion = "([^"]+)"', document)[1])
    if any(value != expected for value in versions):
        raise ValueError(f"Release tag {tag} disagrees with embedded versions {versions}")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    directory = Path(sys.argv[1])
    verify_assets(directory)
    license_source = root / "frontend/node_modules/glisse/LICENSE"
    if (directory / "glisse-LICENSE.txt").read_bytes() != license_source.read_bytes():
        raise ValueError("The staged Glisse license differs from the installed package")
    tag = os.environ.get("VITALS_RELEASE_TAG") or (
        os.environ.get("GITHUB_REF_NAME") if os.environ.get("GITHUB_REF_TYPE") == "tag" else None)
    if not tag:
        config = root / "desktop/src-tauri/tauri.conf.json"
        version = json.loads(config.read_text(encoding="utf-8"))["version"]
        tag = f"v{version}"
    verify_release(root, tag)
