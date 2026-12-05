from pathlib import Path
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.tests.hostauth import HOST_DENIAL, host_client
from backend.main import create_app
from backend.updates import APP_VERSION, RELEASE_API, release_details


REPO = "https://github.com/charleszhang309/Vitals"


def mock_client(tmp_path, handler, *, host=False):
    app = create_app(data_dir=tmp_path / "data", config_path=tmp_path / "config.json", static_dir=tmp_path / "static")
    app.state.external_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    if host:
        return host_client(app)
    return TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 50000))


def test_city_search_returns_only_usable_candidates(tmp_path):
    calls = []

    def geocode(request):
        assert request.url.host == "geocoding-api.open-meteo.com"
        calls.append(request.url.path)
        language = request.url.params["language"]
        if request.url.path == "/v1/get":
            assert dict(request.url.params) == {"id": "6167865", "language": "en"}
            return httpx.Response(200, json={"id": 6167865, "name": "Toronto"})
        assert request.url.path == "/v1/search"
        assert dict(request.url.params) == {"name": "多伦多", "count": "6", "language": language, "format": "json"}
        if language == "en":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"results": [
            {"id": 6167865, "name": "多伦多", "admin1": "安大略", "country": "加拿大", "latitude": 43.7,
             "longitude": -79.4, "timezone": "America/Toronto", "population": 100},
            {"name": "Invalid", "latitude": 200, "longitude": 1, "timezone": "Invalid/Zone"},
        ]})

    client = mock_client(tmp_path, geocode, host=True)
    assert client.get("/api/setup/geocode", params={"q": " 多伦多 "}).json() == [
        {"id": 6167865, "name": "多伦多", "name_en": "Toronto", "name_zh": "多伦多", "admin1": "安大略",
         "country": "加拿大", "latitude": 43.7, "longitude": -79.4, "timezone": "America/Toronto"},
    ]
    assert client.get("/api/setup/geocode", params={"q": " "}).status_code == 422
    denied = client.get("/api/setup/geocode", params={"q": "多伦多"},
                        headers={"X-Forwarded-For": "100.80.1.2"})
    assert denied.status_code == 403 and denied.json() == HOST_DENIAL
    assert calls == ["/v1/search", "/v1/get"]


def test_city_search_handles_no_matches_and_timeout(tmp_path):
    def geocode(request):
        if request.url.params["name"] == "unavailable":
            raise httpx.ReadTimeout("provider timed out")
        return httpx.Response(200, json={"generationtime_ms": 0.4})

    client = mock_client(tmp_path, geocode, host=True)
    assert client.get("/api/setup/geocode", params={"q": "missing"}).json() == []
    assert client.get("/api/setup/geocode", params={"q": "unavailable"}).status_code == 502


@pytest.mark.parametrize(("platform", "asset"), [
    ("windows", "Vitals_3.1.10_x64-setup.exe"),
    ("macos", "Vitals_3.1.10_x64.dmg"),
    ("linux", None),
])
def test_update_checks_semver_selects_platform_asset_and_caches(tmp_path, monkeypatch, platform, asset):
    current = "3.1.9"
    monkeypatch.setattr("backend.updates.APP_VERSION", current)
    calls = []
    page = f"{REPO}/releases/tag/v3.1.10"
    base = f"{REPO}/releases/download/v3.1.10"

    def release(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"tag_name": "v3.1.10", "html_url": page, "body": "Update notes", "assets": [
            {"name": "external.exe", "browser_download_url": "https://example.invalid/download.exe"},
            {"name": "Vitals_3.1.10_arm64-setup.exe", "browser_download_url": f"{base}/Vitals_3.1.10_arm64-setup.exe"},
            {"name": "Vitals_3.1.10_x64-setup.exe", "browser_download_url": f"{base}/Vitals_3.1.10_x64-setup.exe"},
            {"name": "Vitals_3.1.10_x64.dmg", "browser_download_url": f"{base}/Vitals_3.1.10_x64.dmg"},
        ]})

    monkeypatch.setattr("backend.main.host_identity", lambda: {"platform": platform, "name": "test"})
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    client = mock_client(tmp_path, release)
    assert client.get("/api/system/version").json() == {"version": current, "build_id": None, "architecture": "x64", "platform": platform, "desktop": False}
    for _ in range(2):
        assert client.get("/api/system/update/check").json() == {
            "current_version": current, "latest_version": "3.1.10", "latest_build": "3.1.10", "has_update": True,
            "release_url": page, "notes": "Update notes", "download_url": f"{base}/{asset}" if asset else page,
            "channel": "stable", "latest_prerelease": False,
        }
    assert calls == ["https://api.github.com/repos/charleszhang309/Vitals/releases/latest"]


@pytest.mark.parametrize(("current", "has_update"), [("3.5.10", True), ("3.5.11", False)])
def test_update_compares_stable_asset_build_to_current_version(tmp_path, monkeypatch, current, has_update):
    monkeypatch.setattr("backend.updates.APP_VERSION", current)
    release = {"tag_name": "v3.5", "assets": [
        {"name": "Vitals_3.5.11_aarch64.dmg"},
        {"name": "Vitals_3.5.11_x64-setup.exe"},
        {"name": "vitals_3.5.10_x64-setup.exe"},
        {"name": "checksums.txt"},
    ]}
    client = mock_client(tmp_path, lambda _: httpx.Response(200, json=release))
    response = client.get("/api/system/update/check")
    assert response.status_code == 200
    result = response.json()
    assert result["latest_version"] == "3.5"
    assert result["latest_build"] == "3.5.11"
    assert result["has_update"] is has_update


def test_beta_selects_highest_release_and_caches_separately(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.updates.APP_VERSION", "3.5.0-beta.2")
    stable = {"tag_name": "v3.4", "assets": [{"name": "Vitals_3.4.0_x64-setup.exe"}]}
    calls = []

    def release(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json=stable)
        assert request.url.params["per_page"] == "30"
        return httpx.Response(200, json=[
            {"tag_name": "v8.0.0", "draft": True},
            {"tag_name": "v3.5.0-beta.9", "prerelease": True},
            {"tag_name": "invalid"},
            {"tag_name": "v3.5.0-beta.10", "prerelease": True},
            stable,
        ])

    client = mock_client(tmp_path, release)
    path = "/api/system/update/check"
    for _ in range(2):
        release_info = client.get(path).json()
        assert release_info["channel"] == "stable"
        assert release_info["latest_build"] == "3.4.0"
        assert release_info["has_update"] is release_info["latest_prerelease"] is False
        beta = client.get(path, params={"channel": "beta"}).json()
        assert beta["channel"] == "beta" and beta["latest_build"] == "3.5.0-beta.10"
        assert beta["has_update"] is beta["latest_prerelease"] is True
    assert client.get(path, params={"channel": "nightly"}).status_code == 422
    assert calls == ["/repos/charleszhang309/Vitals/releases/latest", "/repos/charleszhang309/Vitals/releases"]


def test_beta_can_select_legacy_stable_over_prerelease(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.updates.APP_VERSION", "3.5.0-beta.2")
    client = mock_client(tmp_path, lambda _: httpx.Response(200, json=[
        {"tag_name": "v3.5.0-beta.3", "prerelease": True},
        {"tag_name": "v3.5", "assets": [{"name": "Vitals_3.5.0_x64-setup.exe"}]},
    ]))
    result = client.get("/api/system/update/check?channel=beta").json()
    assert result["has_update"] is True and result["latest_prerelease"] is False
    assert result["latest_version"] == "3.5" and result["latest_build"] == "3.5.0"


def test_beta_selects_highest_across_linked_pages_and_caps_fetches(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.updates.APP_VERSION", "3.5.0-beta.2")
    calls = []

    def release(request):
        page = int(request.url.params.get("page", "1"))
        calls.append(page)
        version = "v3.5.0-beta.10" if page == 2 else f"v3.4.{page}"
        next_url = f"{RELEASE_API}?per_page=30&page={page + 1}"
        last_url = f"{RELEASE_API}?per_page=30&page=20"
        return httpx.Response(200, json=[{"tag_name": version, "prerelease": page == 2}],
                              headers={"Link": f'<{last_url}>; rel="last", <{next_url}>; rel="next"'})

    client = mock_client(tmp_path, release)
    path = "/api/system/update/check?channel=beta"
    for _ in range(2):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()["latest_build"] == "3.5.0-beta.10"
        assert response.json()["has_update"] is response.json()["latest_prerelease"] is True
    assert calls == [1, 2, 3, 4, 5]


def test_beta_404_uses_short_error_cache_and_empty_list_is_success(tmp_path, monkeypatch):
    now = 100
    calls = []
    monkeypatch.setattr("backend.updates.monotonic", lambda: now)

    def release(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/latest") or now < 130:
            return httpx.Response(404)
        return httpx.Response(200, json=[])

    client = mock_client(tmp_path, release)
    path = "/api/system/update/check"
    beta = {"channel": "beta"}
    assert client.get(path, params=beta).status_code == 502
    assert client.get(path).json()["latest_version"] is None
    now = 129
    assert client.get(path, params=beta).status_code == 502
    assert len(calls) == 2
    now = 130
    response = client.get(path, params=beta)
    assert response.status_code == 200 and response.json()["latest_version"] is None
    assert client.get(path, params=beta).json()["has_update"] is False
    assert client.get(path).status_code == 200
    release_path = httpx.URL(RELEASE_API).path
    assert calls == [release_path, f"{release_path}/latest", release_path]


def test_release_details_resolves_v3_4_assets():
    release = {"tag_name": "v3.4", "assets": [
        {"name": "Vitals_3.4.0_aarch64.dmg"},
        {"name": "Vitals_3.4.0_x64-setup.exe"},
        {"name": "Vitals_3.4.0_x64_en-US.msi"},
    ]}
    assert release_details(release, "windows")["latest_build"] == "3.4.0"


@pytest.mark.parametrize("asset_names", [
    ["checksums.txt", "Vitals_3.5.011_x64-setup.exe"],
    ["Vitals_3.5.11_aarch64.dmg", "Vitals_3.5.12_x64-setup.exe"],
    ["Vitals_3.4.11_x64-setup.exe"],
])
def test_release_details_rejects_invalid_stable_assets(asset_names):
    release = {"tag_name": "v3.5", "assets": [{"name": name} for name in asset_names]}
    with pytest.raises(ValueError):
        release_details(release, "windows")


@pytest.mark.parametrize("tag", [f"v{APP_VERSION}+build.5", "v0.9.0-rc.10", "v1.99.99"])
def test_update_does_not_offer_equal_or_older_versions(tmp_path, tag):
    client = mock_client(tmp_path, lambda _: httpx.Response(200, json={"tag_name": tag, "assets": []}))
    result = client.get("/api/system/update/check").json()
    assert result["has_update"] is False
    assert result["latest_build"] == tag.removeprefix("v")


def test_update_distinguishes_no_release_from_github_failure(tmp_path):
    no_release = mock_client(tmp_path, lambda _: httpx.Response(404))
    result = no_release.get("/api/system/update/check")
    assert result.status_code == 200
    assert result.json()["latest_version"] is None
    assert result.json()["latest_build"] is None
    unavailable = mock_client(tmp_path, lambda _: httpx.Response(429))
    assert unavailable.get("/api/system/update/check").status_code == 502


def test_version_matches_frontend_and_desktop_metadata():
    root = Path(__file__).resolve().parents[2]
    for file in ("frontend/package.json", "desktop/src-tauri/tauri.conf.json"):
        assert json.loads((root / file).read_text(encoding="utf-8"))["version"] == APP_VERSION


def test_version_detects_a_new_frontend_without_a_backend_restart(tmp_path):
    client = mock_client(tmp_path, lambda _: httpx.Response(404))
    index = tmp_path / "static" / "index.html"
    assert client.get("/api/system/version").json()["build_id"] is None
    index.parent.mkdir()
    index.write_text("<script src='/assets/first.js'></script>", encoding="utf-8")
    first = client.get("/api/system/version")
    assert first.headers["cache-control"] == "no-store"
    assert client.get("/api/system/version").json()["build_id"] == first.json()["build_id"]
    index.write_text("<script src='/assets/second.js'></script>", encoding="utf-8")
    second = client.get("/api/system/version").json()
    assert second["version"] == first.json()["version"]
    assert second["build_id"] and second["build_id"] != first.json()["build_id"]
