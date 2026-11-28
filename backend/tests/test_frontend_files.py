from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from backend.main import create_app
from desktop.scripts.check_frontend import verify_assets


def test_static_cache_headers(tmp_path):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    for name in ("index.html", "assets/main-abcd.js", "manifest.webmanifest", "icon.svg"):
        (static / name).write_text("fixture", encoding="utf-8")
    app = create_app(config_path=tmp_path / "config.json", data_dir=tmp_path / "data", static_dir=static)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    for path in ("/", "/index.html", "/manifest.webmanifest", "/icon.svg", "/assets/main-abcd.js"):
        response = client.get(path)
        assert response.status_code == 200
        expected = "public, max-age=31536000, immutable" if path.startswith("/assets/") else "no-cache"
        assert response.headers["cache-control"] == expected
        conditional = client.get(path, headers={"If-None-Match": response.headers["etag"]})
        assert conditional.status_code == 304
        assert conditional.headers["cache-control"] == expected


def test_built_frontend_references_exist():
    verify_assets(Path(__file__).resolve().parents[1] / "static")


def test_packaging_rejects_missing_entry_chunk(tmp_path):
    (tmp_path / "index.html").write_text('<script src="/assets/missing.js"></script>', encoding="utf-8")
    with pytest.raises(ValueError, match="missing.js"):
        verify_assets(tmp_path)
