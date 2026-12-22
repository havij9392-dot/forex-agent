from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import get_settings
from .util import iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    url TEXT,
    last_ok_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    ok_count INTEGER NOT NULL DEFAULT 0,
    err_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS raw_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    url TEXT,
    content_hash TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(source, content_hash)
);

CREATE TABLE IF NOT EXISTS news_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_url TEXT,
    external_id TEXT NOT NULL,
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT,
    url TEXT,
    content TEXT,
    content_fetched_at TEXT,
    importance INTEGER NOT NULL DEFAULT 1,
    cluster_id INTEGER,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_news_pub ON news_items(published_at);

CREATE TABLE IF NOT EXISTS news_entities (
    news_id INTEGER PRIMARY KEY,
    currencies TEXT NOT NULL DEFAULT '',
    countries TEXT NOT NULL DEFAULT '',
    topics TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS calendar_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    country TEXT NOT NULL,
    title TEXT NOT NULL,
    event_time TEXT NOT NULL,
    impact TEXT,
    impact_rank INTEGER NOT NULL DEFAULT 0,
    forecast TEXT,
    previous TEXT,
    actual TEXT,
    actual_at TEXT,
    source TEXT,
    surprise_z REAL,
    surprise_dir INTEGER,
    surprise_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cal_time ON calendar_events(event_time);

CREATE TABLE IF NOT EXISTS macro_observations (
    series_id TEXT NOT NULL,
    obs_date TEXT NOT NULL,
    value REAL,
    source TEXT,
    fetched_at TEXT,
    PRIMARY KEY (series_id, obs_date)
);

CREATE TABLE IF NOT EXISTS quotes (
    pair TEXT NOT NULL,
    ts TEXT NOT NULL,
    bid REAL,
    ask REAL,
    mid REAL,
    spread REAL,
    source TEXT,
    PRIMARY KEY (pair, ts)
);

CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    news_id INTEGER,
    event_id INTEGER,
    kind TEXT NOT NULL,
    model TEXT,
    prompt_version TEXT,
    output_json TEXT,
    confidence REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    action TEXT NOT NULL,
    score REAL,
    confidence REAL,
    reason_code TEXT,
    features_json TEXT
);

CREATE TABLE IF NOT EXISTS signals (
    signal_uid TEXT PRIMARY KEY,
    pair TEXT NOT NULL,
    direction TEXT NOT NULL,
    entry_low REAL,
    entry_high REAL,
    stop_loss REAL,
    take_profit REAL,
    risk_reward REAL,
    issued_at TEXT NOT NULL,
    expires_at TEXT,
    confidence REAL,
    grade TEXT,
    status TEXT NOT NULL DEFAULT 'Active',
    fundamental_reason TEXT,
    sources_json TEXT,
    risks_json TEXT,
    invalidation TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_uid TEXT NOT NULL,
    status TEXT NOT NULL,
    at TEXT NOT NULL,
    price REAL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT,
    action TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    params_json TEXT,
    summary_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_analyses_news ON analyses(news_id, kind);
CREATE INDEX IF NOT EXISTS idx_decisions_pair ON decisions(pair, decided_at);
CREATE INDEX IF NOT EXISTS idx_signals_status ON signals(status);
CREATE INDEX IF NOT EXISTS idx_signal_events_uid ON signal_events(signal_uid);
"""


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    settings = get_settings()
    path = Path(db_path) if db_path else settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def audit(conn: sqlite3.Connection, action: str, detail: str = "", actor: str = "system") -> None:
    conn.execute(
        "INSERT INTO audit_log(at, actor, action, detail) VALUES (?,?,?,?)",
        (iso(utcnow()), actor, action, detail[:2000]),
    )


def record_source(
    conn: sqlite3.Connection, name: str, kind: str, url: str, ok: bool, error: str = ""
) -> None:
    now = iso(utcnow())
    if ok:
        conn.execute(
            """
            INSERT INTO sources(name, kind, url, last_ok_at, ok_count)
            VALUES (?,?,?,?,1)
            ON CONFLICT(name) DO UPDATE SET
                kind=excluded.kind, url=excluded.url,
                last_ok_at=excluded.last_ok_at,
                ok_count=sources.ok_count + 1
            """,
            (name, kind, url, now),
        )
    else:
        conn.execute(
            """
            INSERT INTO sources(name, kind, url, last_error, last_error_at, err_count)
            VALUES (?,?,?,?,?,1)
            ON CONFLICT(name) DO UPDATE SET
                kind=excluded.kind, url=excluded.url,
                last_error=excluded.last_error,
                last_error_at=excluded.last_error_at,
                err_count=sources.err_count + 1
            """,
            (name, kind, url, error[:500], now),
        )


def save_raw(conn: sqlite3.Connection, source: str, url: str, payload: str) -> None:
    from .util import sha256

    conn.execute(
        """
        INSERT OR IGNORE INTO raw_documents(source, fetched_at, url, content_hash, payload)
        VALUES (?,?,?,?,?)
        """,
        (source, iso(utcnow()), url, sha256(payload), payload),
    )
