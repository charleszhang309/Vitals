"""Validate a Deck browser action on both sides of the agent connection."""

from unicodedata import category
from urllib.parse import urlsplit


def validate_url(url: str) -> str:
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or any(char.isspace() or category(char) == "Cc" for char in url)):
        raise ValueError("Deck 网址无效")
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname:
            return url
    except ValueError:
        pass
    raise ValueError("Deck 网址无效")
