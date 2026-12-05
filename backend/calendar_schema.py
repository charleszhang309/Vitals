def initialize_create_targets(db):
    db.execute("""CREATE TABLE IF NOT EXISTS calendar_create_targets (
                  source TEXT NOT NULL, operation TEXT NOT NULL, child TEXT NOT NULL,
                  PRIMARY KEY(source,operation))""")
