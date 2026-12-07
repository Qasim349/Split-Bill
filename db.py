"""Tiny database layer: SQLite locally, Postgres when DATABASE_URL is set.

SQL is written once with `?` placeholders and converted for Postgres.
Dates and timestamps are stored as ISO text and money as integer cents, so
the same schema works on both engines.
"""
import os
import sqlite3


def database_url():
    for key in ("DATABASE_URL", "POSTGRES_URL"):
        value = os.environ.get(key)
        if value:
            return value
    return None


class Database:
    def __init__(self, url=None, sqlite_path=None):
        self.is_pg = bool(url)
        if self.is_pg:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(url, row_factory=dict_row)
        else:
            os.makedirs(os.path.dirname(os.path.abspath(sqlite_path)), exist_ok=True)
            self.conn = sqlite3.connect(sqlite_path)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.is_pg else sql

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def all(self, sql, params=()):
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        row = self.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def insert(self, sql, params=()):
        """INSERT into a table with an `id` column and return the new id."""
        if self.is_pg:
            return self.execute(sql + " RETURNING id", params).fetchone()["id"]
        return self.execute(sql, params).lastrowid

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id {PK},
        name TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'member',
        active INTEGER NOT NULL DEFAULT 1,
        failed_logins INTEGER NOT NULL DEFAULT 0,
        locked_until TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS settings (
        skey TEXT PRIMARY KEY,
        svalue TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS entries (
        id {PK},
        kind TEXT NOT NULL,
        entry_date TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        amount_cents BIGINT NOT NULL,
        paid_by INTEGER REFERENCES users(id),
        user_id INTEGER REFERENCES users(id),
        split_type TEXT,
        receipt_url TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        review_note TEXT NOT NULL DEFAULT '',
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        updated_by INTEGER REFERENCES users(id),
        updated_at TEXT,
        approved_by INTEGER REFERENCES users(id),
        approved_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS entry_shares (
        entry_id INTEGER NOT NULL REFERENCES entries(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        amount_cents BIGINT NOT NULL,
        weight TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (entry_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        id {PK},
        entry_id INTEGER,
        user_id INTEGER,
        action TEXT NOT NULL,
        detail TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_entries_date ON entries (entry_date)",
    "CREATE INDEX IF NOT EXISTS idx_entries_status ON entries (status)",
    "CREATE INDEX IF NOT EXISTS idx_audit_entry ON audit_log (entry_id)",
]


def ensure_schema(db):
    pk = "SERIAL PRIMARY KEY" if db.is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    for attempt in range(2):
        try:
            for stmt in SCHEMA:
                db.execute(stmt.replace("{PK}", pk))
            db.commit()
            return
        except Exception:
            # Two cold starts can race on CREATE TABLE in Postgres; retry once.
            db.rollback()
            if attempt == 1:
                raise
