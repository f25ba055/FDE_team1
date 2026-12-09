import sqlite3
from contextlib import contextmanager

from flask import current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    customer TEXT NOT NULL,
    product TEXT NOT NULL,
    specifications TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    requested_due_date TEXT NOT NULL,
    order_number TEXT,
    delivery_address TEXT,
    note TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS processes (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects (id),
    revision INTEGER NOT NULL,
    step TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting', 'in_progress', 'completed', 'superseded'))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_process ON processes (project_id)
    WHERE status IN ('waiting', 'in_progress');

CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    process_id INTEGER NOT NULL REFERENCES processes (id),
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('confirmation', 'approval')),
    message TEXT NOT NULL,
    response TEXT,
    confirmed_due_date TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'returned', 'superseded')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    answered_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_pending_request ON requests (process_id)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS shipments (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL UNIQUE REFERENCES projects (id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    shipped_on TEXT NOT NULL,
    carrier TEXT,
    tracking_number TEXT,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 工程予定(制作が「工程予定をシステムに入力」する内容)。processes は業務フローの段階なので別に持つ
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects (id),
    revision INTEGER NOT NULL,
    process_name TEXT NOT NULL,
    facility TEXT NOT NULL DEFAULT '',
    person TEXT NOT NULL DEFAULT '',
    planned_start TEXT NOT NULL,
    planned_end TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (planned_end > planned_start)
);

CREATE TABLE IF NOT EXISTS initial_data (
    name TEXT PRIMARY KEY
);
"""


def open_database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def get_db():
    if "db" not in g:
        g.db = open_database(current_app.config["DATABASE"])
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def write_transaction(db):
    # Reserve the write lock before reading the current workflow state.
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def init_db(seed_project):
    db = get_db()
    db.executescript(SCHEMA)
    with write_transaction(db):
        columns = {column["name"] for column in db.execute("PRAGMA table_info(projects)")}
        if "note" not in columns:
            db.execute("ALTER TABLE projects ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if current_app.config["SEED_DEMO_DATA"]:
            marker = db.execute(
                "INSERT OR IGNORE INTO initial_data (name) VALUES (?)", ("demo",)
            )
            if marker.rowcount:
                seed_project(db)
