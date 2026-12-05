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
        preview = client.get("/api/scratchpad/clear/preview").json()
        assert (preview["count"], preview["bytes"], set(preview["ids"])) == (3, 8, {"3", "4", "5"})
        late = store.add_file(BytesIO(b"new"), "later.txt", 3, "text/plain")
        store.set_pin(5, True)
        assert client.post("/api/scratchpad/clear").status_code == 422
        assert client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]}, json=preview["ids"]).json() == {"deleted": 2, "freed_bytes": 3}
        assert {item["id"] for item in client.get("/api/scratchpad").json()} == {kept_text["id"], kept_file["id"], 5, late["id"]}
        assert len(list(store.uploads.iterdir())) == 3
        assert kept_path.read_bytes() == b"kept"
        assert client.get("/api/scratchpad/clear/preview").json() == {**preview, "count": 1, "bytes": 3, "ids": [str(late["id"])]}
        assert client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]}, json=preview["ids"]).json() == {"deleted": 0, "freed_bytes": 0}


def test_clear_rolls_back_rows_and_tombstones_when_an_attachment_is_busy(tmp_path, monkeypatch):
    store = Scratchpad(tmp_path)
    store.initialize()
    app = FastAPI()
    app.include_router(scratchpad_router(store, 1024))
    with TestClient(app) as client:
        preview = store.clear_preview()
        assert client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]}, json=preview["ids"]).json() == {"deleted": 0, "freed_bytes": 0}
        store.add_text("保留到下一次清理")
        for name in ("first.txt", "second.txt"):
            store.add_file(BytesIO(b"x"), name, 1, "text/plain")
        preview = store.clear_preview()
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
        assert client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]}, json=preview["ids"]).status_code == 409
        assert len(moved) == 1
        assert set(store.uploads.iterdir()) == original_paths
        assert client.get("/api/scratchpad/clear/preview").json() == preview


def test_clear_handles_adjacent_ids_above_javascript_integer_precision(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    with store.connect() as db:
        db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('scratchpad', ?)", (2**53,))
    original = store.add_text("original")
    preview = store.clear_preview()
    late = store.add_text("later")
    assert preview["ids"] == [str(original["id"])]
    app = FastAPI()
    app.include_router(scratchpad_router(store, 1024))
    with TestClient(app) as client:
        assert client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]}, json=preview["ids"]).json()["deleted"] == 1
    assert [row["id"] for row in store.list_items()] == [late["id"]]
