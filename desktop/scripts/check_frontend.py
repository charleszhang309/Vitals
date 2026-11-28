"""Fail packaging if the Vite entry page references an absent local asset."""

from html.parser import HTMLParser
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


if __name__ == "__main__":
    verify_assets(Path(sys.argv[1]))
