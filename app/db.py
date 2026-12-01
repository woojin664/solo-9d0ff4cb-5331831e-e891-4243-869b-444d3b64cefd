"""SQLite 访问层：每请求一个连接，写操作以 BEGIN IMMEDIATE 串行化。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS probe (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    url        TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('primary', 'standby')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS config_meta (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    resource_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS probe_run (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    probe_name     TEXT NOT NULL,
    probe_role     TEXT NOT NULL,
    url            TEXT NOT NULL,
    ok             INTEGER NOT NULL,
    status_code    INTEGER,
    elapsed_ms     INTEGER,
    error          TEXT,
    rate_limited   INTEGER NOT NULL DEFAULT 0,
    limited_source TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 限额尝试账本：每一跳（含重定向后的每一跳）真正发出前先占一条额度。
-- 落库而非放内存：进程重启后窗口内的尝试仍然计数。
CREATE TABLE IF NOT EXISTS rate_limit_attempt (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    attempted_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rl_source_time
    ON rate_limit_attempt (source, attempted_at);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DB_PATH"],
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=15,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _column_names(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def init_db():
    """建表，并对旧版数据库做增量迁移（SQLite 不支持 IF NOT EXISTS 加列）。"""
    db = get_db()
    db.executescript(SCHEMA)
    run_cols = _column_names(db, "probe_run")
    if "rate_limited" not in run_cols:
        db.execute("ALTER TABLE probe_run ADD COLUMN rate_limited INTEGER NOT NULL DEFAULT 0")
    if "limited_source" not in run_cols:
        db.execute("ALTER TABLE probe_run ADD COLUMN limited_source TEXT")
    db.commit()
