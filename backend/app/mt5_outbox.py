"""Single-worker MT5 outbox. Persist before publishing, delete only on result/cancel."""
import json
import sqlite3
from uuid import uuid4


def new_id():
    return str(uuid4())


class Outbox:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=2, check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, body TEXT NOT NULL)")

        self.db.execute("CREATE TABLE IF NOT EXISTS emergency (id INTEGER PRIMARY KEY CHECK(id=1))")

    def locked(self):
        return self.db.execute("SELECT 1 FROM emergency").fetchone() is not None

    def set_lock(self, locked):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO emergency VALUES (1)" if locked else "DELETE FROM emergency")

    def load(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT body FROM queue ORDER BY rowid")]

    def add(self, cmd):
        with self.db:
            self.db.execute("INSERT INTO queue VALUES (?,?)",
                            (cmd["id"], json.dumps(cmd, allow_nan=False)))

    def remove(self, ids):
        if ids:
            with self.db:
                self.db.executemany("DELETE FROM queue WHERE id=?", [(i,) for i in ids])

    def close(self):
        self.db.close()
