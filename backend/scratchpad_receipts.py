"""Device-scoped Scratchpad delivery receipts. All transitions use the same SQLite transaction."""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS scratchpad_deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, sender TEXT NOT NULL, target TEXT NOT NULL,
        created_at TEXT NOT NULL, delivered_at TEXT, opened_at TEXT, expired INTEGER NOT NULL DEFAULT 0,
        UNIQUE(item_id, sender, target))""")
    db.execute("CREATE INDEX IF NOT EXISTS scratchpad_inbox ON scratchpad_deliveries(target, expired, opened_at)")
    db.execute("CREATE INDEX IF NOT EXISTS scratchpad_outbox ON scratchpad_deliveries(sender, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS scratchpad_expiry ON scratchpad_deliveries(created_at) WHERE expired=0")
    db.execute("CREATE INDEX IF NOT EXISTS scratchpad_undelivered ON scratchpad_deliveries(target,item_id) "
               "WHERE expired=0 AND opened_at IS NULL AND delivered_at IS NULL")


def expire(db, now):
    cutoff = (now - timedelta(days=7)).isoformat()
    return db.execute("UPDATE scratchpad_deliveries SET expired=1 WHERE expired=0 AND created_at<=?", (cutoff,)).rowcount


def send(store, item_id, sender, target):
    now = datetime.now(timezone.utc)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM scratchpad WHERE id=?", (item_id,)).fetchone():
            raise HTTPException(404, "找不到该中转记录")
        expire(db, now)
        args = (item_id, sender, target)
        db.execute("""DELETE FROM scratchpad_deliveries WHERE item_id=? AND sender=? AND target=?
                      AND (expired=1 OR opened_at IS NOT NULL)""", args)
        db.execute("""INSERT OR IGNORE INTO scratchpad_deliveries(item_id,sender,target,created_at)
                      VALUES(?,?,?,?)""", (*args, now.isoformat()))
        return dict(db.execute("SELECT * FROM scratchpad_deliveries WHERE item_id=? AND sender=? AND target=?", args).fetchone())


def attach(store, items, device):
    now = datetime.now(timezone.utc)
    by_id = {item["id"]: item for item in items}
    changed = False
    with store.connect() as db:
        cutoff = (now - timedelta(days=7)).isoformat()
        expired = db.execute("SELECT 1 FROM scratchpad_deliveries WHERE expired=0 AND created_at<=? LIMIT 1",
                             (cutoff,)).fetchone()
        pending = db.execute("""SELECT id,item_id FROM scratchpad_deliveries WHERE target=? AND expired=0
                                AND opened_at IS NULL AND delivered_at IS NULL""", (device,))
        deliver = [row["id"] for row in pending if row["item_id"] in by_id]
        if expired or deliver:
            db.execute("BEGIN IMMEDIATE")
            changed = bool(expire(db, now))
            if deliver:
                changed |= bool(db.executemany("""UPDATE scratchpad_deliveries SET delivered_at=?
                    WHERE id=? AND delivered_at IS NULL AND expired=0 AND opened_at IS NULL""",
                    ((now.isoformat(), receipt_id) for receipt_id in deliver)).rowcount)
        rows = db.execute("""SELECT * FROM scratchpad_deliveries WHERE sender=? OR (target=? AND expired=0
            AND opened_at IS NULL) ORDER BY created_at DESC""", (device, device)).fetchall()
        for row in rows:
            item = by_id.get(row["item_id"])
            if item is None:
                continue
            receipt = dict(row)
            if (receipt["target"] == device and receipt["delivered_at"] and not receipt["expired"]
                    and not receipt["opened_at"]):
                item.setdefault("incoming", []).append(receipt)
            if receipt["sender"] == device:
                item.setdefault("sent", []).append(receipt)
    items.sort(key=lambda i: i.get("incoming", [{}])[0].get("created_at", ""), reverse=True)
    return changed


def open_item(store, item_id, device, received):
    now = datetime.now(timezone.utc)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        expire(db, now)
        ids = ",".join("?" for _ in received)
        return db.execute(f"""UPDATE scratchpad_deliveries SET opened_at=?
            WHERE item_id=? AND target=? AND id IN ({ids}) AND opened_at IS NULL
            AND expired=0 AND delivered_at IS NOT NULL""", (now.isoformat(), item_id, device, *received)).rowcount


def cancel(store, receipt_id, device):
    now = datetime.now(timezone.utc)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        expire(db, now)
        row = db.execute("SELECT * FROM scratchpad_deliveries WHERE id=?", (receipt_id,)).fetchone()
        if not row or row["sender"] != device:
            raise HTTPException(404, "找不到该投递")
        if row["expired"]:
            raise HTTPException(410, "已过期")
        if row["opened_at"]:
            raise HTTPException(409, "该投递已打开")
        db.execute("DELETE FROM scratchpad_deliveries WHERE id=?", (receipt_id,))
        return True
