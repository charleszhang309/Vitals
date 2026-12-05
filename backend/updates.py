"""Current app version and cached GitHub release checks."""

import asyncio
from hashlib import sha256
import platform
import re
import sys
from time import monotonic
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
import httpx

from mac_agent.version import APP_VERSION

REPOSITORY = "https://github.com/charleszhang309/Vitals"
RELEASES_URL = f"{REPOSITORY}/releases"
RELEASE_API = "https://api.github.com/repos/charleszhang309/Vitals/releases"
LATEST_RELEASE_API = f"{RELEASE_API}/latest"
BETA_RELEASE_API = f"{RELEASE_API}?per_page=30"
BETA_PAGE_LIMIT = 5
UpdateChannel = Literal["stable", "beta"]
RELEASE_TTL = 15 * 60
SEMVER_NUMBER = r"(0|[1-9][0-9]*)"
SEMVER_PAIR = rf"{SEMVER_NUMBER}\.{SEMVER_NUMBER}"
SEMVER_CORE = rf"{SEMVER_PAIR}\.{SEMVER_NUMBER}"
SEMVER = re.compile(
    rf"v?{SEMVER_CORE}"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
STABLE_TAG = re.compile(rf"v?{SEMVER_PAIR}")
ASSET_BUILD = re.compile(rf"^Vitals_({SEMVER_CORE})_")
ARCH = re.compile(r"(?<![a-z0-9])(arm64|aarch64|amd64|x86_64|x64|i[3-6]86|x86|universal)(?![a-z0-9])")


def semver_key(version):
    match = SEMVER.fullmatch(version) if isinstance(version, str) and len(version) <= 120 else None
    if match is None:
        raise ValueError("invalid semantic version")
    major, minor, patch, prerelease = match.groups()
    identifiers = prerelease.split(".") if prerelease else []
    if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in identifiers):
        raise ValueError("invalid prerelease identifier")
    priority = tuple((0, int(part)) if part.isdigit() else (1, part) for part in identifiers)
    return int(major), int(minor), int(patch), not prerelease, priority


def architecture(name):
    return {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(name, name)


def choose_download(assets, host_platform, fallback):
    extension = {"windows": ".exe", "macos": ".dmg"}.get(host_platform)
    if not extension or not isinstance(assets, list):
        return fallback
    target = architecture(platform.machine().lower())
    candidates = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name, url = asset.get("name"), asset.get("browser_download_url")
        if not (isinstance(name, str) and name.lower().endswith(extension)
                and isinstance(url, str) and url.lower().startswith(f"{RELEASES_URL.lower()}/download/")):
            continue
        arch = ARCH.search(name.lower())
        machine = architecture(arch[1]) if arch else None
        if machine not in {target, "universal", None}:
            continue
        installer = "setup" in name.lower() or "installer" in name.lower()
        candidates.append(((machine == target, installer, machine == "universal"), url))
    return max(candidates, default=(None, fallback), key=lambda item: item[0])[1]


def stable_build_version(version, assets):
    builds = set()
    if isinstance(assets, list):
        for asset in assets:
            name = asset.get("name") if isinstance(asset, dict) else None
            match = ASSET_BUILD.match(name) if isinstance(name, str) else None
            if match:
                builds.add(match[1])
    if len(builds) != 1:
        raise ValueError("stable release assets must agree on a single build version")
    build, = builds
    if build.rsplit(".", 1)[0] != version:
        raise ValueError("stable release asset build does not match the tag")
    return build


def release_build(document):
    tag = document.get("tag_name")
    if isinstance(tag, str) and STABLE_TAG.fullmatch(tag):
        return stable_build_version(tag.removeprefix("v"), document.get("assets"))
    return tag


def highest_release(documents):
    candidates = []
    for document in documents:
        if not isinstance(document, dict) or document.get("draft"):
            continue
        try:
            key = semver_key(release_build(document))
        except ValueError:
            continue
        candidates.append((key, document))
    return max(candidates, key=lambda item: item[0], default=(None, None))[1]


async def fetch_release(client, channel):
    beta = channel == "beta"
    url = BETA_RELEASE_API if beta else LATEST_RELEASE_API
    releases = []
    for page in range(BETA_PAGE_LIMIT if beta else 1):
        response = await asyncio.wait_for(client.get(
            url, headers={"Accept": "application/vnd.github+json", "User-Agent": f"Vitals/{APP_VERSION}"},
            timeout=5,
        ), timeout=6)
        if not beta and response.status_code == 404:
            return None
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list if beta else dict):
            raise ValueError("invalid release data")
        if not beta:
            return payload
        releases.extend(payload)
        next_link = response.links.get("next", {}).get("url")
        if not next_link or page + 1 == BETA_PAGE_LIMIT:
            break
        url = response.request.url.join(next_link)
        if url.scheme != "https" or url.netloc != b"api.github.com":
            raise ValueError("unexpected GitHub pagination origin")
    return highest_release(releases)


def release_details(document, host_platform, channel: UpdateChannel = "stable"):
    result = {"current_version": APP_VERSION, "latest_version": None, "latest_build": None, "has_update": False,
              "release_url": RELEASES_URL, "notes": "", "download_url": RELEASES_URL,
              "channel": channel, "latest_prerelease": False}
    if document is None:
        return result
    tag = document.get("tag_name")
    assets = document.get("assets")
    build = release_build(document)
    latest = semver_key(build)
    page = document.get("html_url")
    if isinstance(page, str) and page.lower().startswith(f"{RELEASES_URL.lower()}/tag/"):
        result["release_url"] = page
    notes = document.get("body")
    result.update(latest_version=tag.removeprefix("v"), latest_build=build.removeprefix("v"),
                  has_update=latest > semver_key(APP_VERSION),
                  latest_prerelease=document.get("prerelease") is True,
                  notes=notes[:16_000] if isinstance(notes, str) else "",
                  download_url=choose_download(assets, host_platform, result["release_url"]))
    return result


def updates_router(host_platform, index_path):
    router = APIRouter(prefix="/api/system")
    locks = {channel: asyncio.Lock() for channel in ("stable", "beta")}
    cache = {}

    @router.get("/version")
    def version(response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            build_id = sha256(index_path.read_bytes()).hexdigest()[:16]
        except OSError:
            build_id = None
        return {"version": APP_VERSION, "build_id": build_id,
                "architecture": architecture(platform.machine().lower()),
                "platform": host_platform, "desktop": bool(getattr(sys, "frozen", False))}

    @router.get("/update/check")
    async def check_updates(request: Request, channel: UpdateChannel = "stable"):
        async with locks[channel]:
            result, expires = cache.get(channel, (None, 0.0))
            if monotonic() >= expires:
                try:
                    payload = await fetch_release(request.app.state.external_client, channel)
                    result = release_details(payload, host_platform, channel)
                    expires = monotonic() + RELEASE_TTL
                except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
                    result = None
                    expires = monotonic() + 30
                cache[channel] = result, expires
            if result is None:
                raise HTTPException(502, "暂时无法从 GitHub 查找更新，请稍后重试")
            return result

    return router
