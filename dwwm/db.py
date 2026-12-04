"""SQLite state store for dwwm: the file index, the page tree, run
history, and the task-packet ledger (see tasks.py).

The DB file itself is binary, so the store also maintains a Base64
text sidecar (wiki.db.b64) next to it: open_db restores wiki.db from
the sidecar when only the sidecar is present (e.g. the wiki arrived
as a fresh clone of a repository, where the sidecar is the form the
state is committed in), and closing the connection rewrites the
sidecar from the final DB bytes. The sidecar is the normal, complete
way the state DB is delivered inside a repository."""

import base64
import binascii
import json
import os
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
DB_FILE = "wiki.db"
SIDECAR_FILE = "wiki.db.b64"

_SQLITE_MAGIC = b"SQLite format 3\x00"


class SidecarError(RuntimeError):
    """wiki.db.b64 is present but cannot be decoded into a state DB.
    Raised instead of silently reinitialising the state over it."""


def _restore_sidecar(state_dir: Path) -> None:
    """Materialise wiki.db from wiki.db.b64 when only the sidecar is
    present. Written via a temp file + rename, so an interrupted
    restore never leaves a torn DB behind."""
    db_path = state_dir / DB_FILE
    sidecar = state_dir / SIDECAR_FILE
    if db_path.exists() or not sidecar.exists():
        return
    try:
        raw = base64.b64decode("".join(sidecar.read_text().split()),
                               validate=True)
    except (OSError, ValueError) as e:  # binascii.Error is a ValueError
        raise SidecarError(
            f"cannot restore wiki state: {sidecar} is not valid "
            f"Base64 ({e}); fix or remove it — the state will not be "
            "silently reinitialised") from e
    if not raw.startswith(_SQLITE_MAGIC):
        raise SidecarError(
            f"cannot restore wiki state: {sidecar} does not decode to "
            "a SQLite database; fix or remove it — the state will not "
            "be silently reinitialised")
    # A previous life may have left WAL side files behind; with no DB
    # file they are orphans, and SQLite would replay the stale WAL
    # into the restored DB. Drop them before materialising it.
    for suffix in ("-wal", "-shm"):
        orphan = state_dir / (DB_FILE + suffix)
        if orphan.exists():
            orphan.unlink()
    tmp = state_dir / (DB_FILE + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, db_path)


def save_sidecar(state_dir: Path) -> None:
    """Rewrite wiki.db.b64 from the current wiki.db bytes (Base64
    text, 76-column lines). A no-op when no DB file exists, and also
    when the existing sidecar already decodes to exactly those bytes
    — so read-only commands (tasks, verify) leave the delivered tree
    untouched. Callers must invoke this only once the connection is
    closed, so the WAL has been checkpointed into the DB file."""
    db_path = state_dir / DB_FILE
    if not db_path.exists():
        return
    data = db_path.read_bytes()
    sidecar = state_dir / SIDECAR_FILE
    if sidecar.exists():
        try:
            existing = base64.b64decode(
                "".join(sidecar.read_text().split()), validate=True)
        except (OSError, ValueError):  # unreadable sidecar: rewrite it
            existing = None
        if existing == data:
            return
    text = base64.encodebytes(data).decode("ascii")
    tmp = state_dir / (SIDECAR_FILE + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, sidecar)


class _Connection(sqlite3.Connection):
    """A state-DB connection that refreshes the Base64 sidecar when
    closed: checkpoint the WAL, close, then encode the final DB
    bytes. `state_dir` is set by open_db and cleared by the first
    close(), which makes close() explicitly idempotent."""

    state_dir: Path | None = None

    def close(self) -> None:
        state_dir, self.state_dir = self.state_dir, None
        if state_dir is None:
            super().close()  # already closed once; nothing left to save
            return
        try:
            self.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass  # connection already torn down; nothing to checkpoint
        super().close()
        save_sidecar(state_dir)


def open_db(out_dir: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the wiki state DB under <out>/.dwwm/.
    When wiki.db is absent but wiki.db.b64 is present, the DB is
    first restored from the sidecar."""
    state_dir = Path(out_dir) / STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "logs").mkdir(exist_ok=True)
    _restore_sidecar(state_dir)
    db = sqlite3.connect(state_dir / DB_FILE, factory=_Connection)
    db.state_dir = state_dir
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        _migrate(db)
    except BaseException:
        db.close()  # don't leak the connection (or its file lock)
        raise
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
