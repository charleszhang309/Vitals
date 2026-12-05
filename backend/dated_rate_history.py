"""Keep the provider's trading date alongside each hourly quote collected by the hub."""

from .rate_history import HOUR, RateHistory


def latest_quotes(db):
    return {(base, target): (rate, day) for base, target, rate, day, _ in db.execute("""
        SELECT base,target,rate,rate_date,MAX(hour) FROM rate_snapshots GROUP BY base,target
    """)}


class DatedRateHistory(RateHistory):
    def initialize(self):
        super().initialize()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if "rate_date" not in {row[1] for row in db.execute("PRAGMA table_info(rate_snapshots)")}:
                db.execute("ALTER TABLE rate_snapshots ADD COLUMN rate_date TEXT")

    def store(self, hour, quotes):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            before = latest_quotes(db)
            db.executemany("""INSERT OR IGNORE INTO rate_snapshots(base,target,hour,rate,rate_date)
                              VALUES (?,?,?,?,?)""", (
                (item["base"], item["target"], hour, item["rate"], item.get("date"))
                for item in quotes if item["status"] == "live" and item["base"] != item["target"]
            ))
            db.execute("DELETE FROM rate_snapshots WHERE hour < ?", (hour - 48 * HOUR,))
            changed = db.total_changes and before != latest_quotes(db)
            if changed and db.execute("SELECT 1 FROM sqlite_schema WHERE name='expense_revision'").fetchone():
                db.execute("UPDATE expense_revision SET token=lower(hex(randomblob(16))) WHERE id=1")
