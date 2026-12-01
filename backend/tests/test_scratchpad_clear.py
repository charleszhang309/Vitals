from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.scratchpad import Scratchpad, scratchpad_router


def test_clear_keeps_pinned_items_and_counts_only_unpinned_attachment_bytes(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    app = FastAPI()
    app.include_router(scratchpad_router(store, 1024))
    kept_text = store.add_text("保留")
    kept_file = store.add_file(BytesIO(b"kept"), "kept.txt", 4, "text/plain")
    store.set_pin(kept_text["id"], True)
    store.set_pin(kept_file["id"], True)
    [kept_path] = list(store.uploads.iterdir())
    store.add_text("删除")
    store.add_file(BytesIO(b"abc"), "first.txt", 3, "text/plain")
    store.add_file(BytesIO(b"12345"), "second.txt", 5, "text/plain")

    with TestClient(app) as client:
        assert client.get("/api/scratchpad/clear/preview").json() == {"count": 3, "bytes": 8}
        assert client.post("/api/scratchpad/clear").json() == {"deleted": 3, "freed_bytes": 8}
        assert {item["id"] for item in client.get("/api/scratchpad").json()} == {kept_text["id"], kept_file["id"]}
        assert list(store.uploads.iterdir()) == [kept_path]
        assert kept_path.read_bytes() == b"kept"
        assert client.get("/api/scratchpad/clear/preview").json() == {"count": 0, "bytes": 0}
        assert client.post("/api/scratchpad/clear").json() == {"deleted": 0, "freed_bytes": 0}


def test_clear_rolls_back_rows_and_tombstones_when_an_attachment_is_busy(tmp_path, monkeypatch):
    store = Scratchpad(tmp_path)
    store.initialize()
    app = FastAPI()
    app.include_router(scratchpad_router(store, 1024))
    with TestClient(app) as client:
        assert client.post("/api/scratchpad/clear").json() == {"deleted": 0, "freed_bytes": 0}
        store.add_text("保留到下一次清理")
        for name in ("first.txt", "second.txt"):
            store.add_file(BytesIO(b"x"), name, 1, "text/plain")
        original_paths = set(store.uploads.iterdir())
        path_type = type(store.uploads)
        rename = path_type.rename
        moved = []

        def fail_second_attachment(path, target):
            if moved:
                raise PermissionError("attachment in use")
            moved.append(path)
            return rename(path, target)

        monkeypatch.setattr(path_type, "rename", fail_second_attachment)
        assert client.post("/api/scratchpad/clear").status_code == 409
        assert len(moved) == 1
        assert set(store.uploads.iterdir()) == original_paths
        assert client.get("/api/scratchpad/clear/preview").json() == {"count": 3, "bytes": 2}
