"""SQLite state store for dwwm: the file index, the page tree, run
history, and the task-packet ledger (see tasks.py)."""

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path   TEXT PRIMARY KEY,
    lang   TEXT,
    sha256 TEXT NOT NULL,
    bytes  INTEGER,
    lines  INTEGER
);

CREATE TABLE IF NOT EXISTS deps (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    PRIMARY KEY (src, dst)
);

CREATE TABLE IF NOT EXISTS pages (
    id       TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    file     TEXT NOT NULL,
    parent   TEXT REFERENCES pages(id),
    kind     TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    lang       TEXT,  -- language of the content on disk; NULL = 'en'
    title_lang TEXT   -- language `title` was written in; NULL = 'en'
);

CREATE TABLE IF NOT EXISTS page_sources (
    page_id TEXT NOT NULL,
    src     TEXT NOT NULL,
    PRIMARY KEY (page_id, src)
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT,
    detail      TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    title       TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempt     INTEGER NOT NULL DEFAULT 1,
    context     TEXT,
    done_status TEXT,
    error       TEXT,
    created_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_deps_dst ON deps(dst);
CREATE INDEX IF NOT EXISTS idx_page_sources_src ON page_sources(src);
"""

STATE_DIR = ".dwwm"


def open_db(out_dir: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the wiki state DB under <out>/.dwwm/."""
    state_dir = Path(out_dir) / STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "logs").mkdir(exist_ok=True)
    db = sqlite3.connect(state_dir / "wiki.db")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    _migrate(db)
    return db


def _migrate(db: sqlite3.Connection) -> None:
    """Bring a DB created by an older dwwm up to the current SCHEMA."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(pages)")}
    # Every wiki before these columns existed was generated in English;
    # NULL is read as 'en' (see page_lang).
    for col in ("lang", "title_lang"):
        if col not in cols:
            db.execute(f"ALTER TABLE pages ADD COLUMN {col} TEXT")
    db.commit()


DEFAULT_LANG = "en"


def page_lang(value: str | None) -> str:
    """Effective language of a page row's `lang` column."""
    return value or DEFAULT_LANG


def get_state(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_state(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO state(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


def record_run(db: sqlite3.Connection, kind: str, started: str,
               finished: str, detail: dict) -> None:
    db.execute(
        "INSERT INTO runs(kind,started_at,finished_at,detail) VALUES(?,?,?,?)",
        (kind, started, finished, json.dumps(detail)),
    )
    db.commit()


def all_pages(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT id,title,file,parent,kind,status,attempts,lang,title_lang "
        "FROM pages ORDER BY id").fetchall()
    return [
        dict(id=r[0], title=r[1], file=r[2], parent=r[3], kind=r[4],
             status=r[5], attempts=r[6], lang=r[7], title_lang=r[8])
        for r in rows
    ]


def page_sources(db: sqlite3.Connection, page_id: str) -> list[str]:
    from .indexer import is_test_file  # test code is never a page source
    return [r[0] for r in db.execute(
        "SELECT src FROM page_sources WHERE page_id=? ORDER BY src", (page_id,)
    ) if not is_test_file(r[0])]
