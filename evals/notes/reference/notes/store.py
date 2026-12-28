"""The SQLite file. One connection, and one request at a time inside it."""

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterator

TABLES = """
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
  page_size INTEGER NOT NULL DEFAULT 20, theme TEXT NOT NULL DEFAULT 'system',
  show_email INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  account INTEGER NOT NULL REFERENCES accounts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS failures (
  email TEXT PRIMARY KEY, count INTEGER NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account INTEGER NOT NULL REFERENCES accounts ON DELETE CASCADE,
  title TEXT NOT NULL, body TEXT NOT NULL, tags TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1, created TEXT NOT NULL, updated TEXT NOT NULL,
  link TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS by_account ON notes (account);
"""


class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA foreign_keys = ON; PRAGMA secure_delete = ON;" + TABLES)

    @contextlib.contextmanager
    def change(self) -> Iterator[sqlite3.Connection]:
        """All of the changes inside are kept, or none."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")


def note(row: sqlite3.Row) -> dict:
    names = ("id", "title", "body", "version", "created", "updated")
    return {
        **{name: row[name] for name in names},
        "tags": json.loads(row["tags"]),
        "shared": row["link"] is not None,
    }
