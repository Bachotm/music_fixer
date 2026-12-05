import sqlite3
import threading
import time

from . import config

_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime REAL,
    status TEXT DEFAULT 'new',      -- new | identified | review | applied | unmatched | error
    source TEXT,                    -- acoustid | shazam | tags | manual
    confidence TEXT,                -- high | low
    duration REAL,
    old_artist TEXT, old_title TEXT, old_album TEXT,
    artist TEXT, title TEXT, album TEXT, album_artist TEXT,
    year TEXT, track INTEGER, disc INTEGER, genre TEXT, isrc TEXT,
    cover_url TEXT,
    deezer_track_id TEXT, deezer_album_id TEXT, upc TEXT,
    mb_recording_id TEXT, mb_release_id TEXT, mb_releasegroup_id TEXT,
    mb_artist_id TEXT, mb_track_id TEXT,
    fingerprint TEXT,
    acoustid_submitted INTEGER DEFAULT 0,
    src_artist TEXT,                -- латинското име, ако е заменено с кирилица
    note TEXT,
    updated REAL
);
CREATE INDEX IF NOT EXISTS files_status ON files(status);
CREATE INDEX IF NOT EXISTS files_dz_album ON files(deezer_album_id);

CREATE TABLE IF NOT EXISTS mb_queue (
    deezer_album_id TEXT PRIMARY KEY,
    artist TEXT, album TEXT, upc TEXT, year TEXT, tracks INTEGER,
    status TEXT DEFAULT 'pending',  -- pending | imported | ignored
    mb_release_id TEXT,
    added REAL, checked REAL
);

CREATE TABLE IF NOT EXISTS artist_alias (
    latin TEXT PRIMARY KEY,         -- нормализирано латинско име
    preferred TEXT NOT NULL,        -- как да се пише в таговете
    mb_artist_id TEXT
);
"""


def conn():
    global _conn
    with _lock:
        if _conn is None:
            _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.executescript(SCHEMA)
            have = {r[1] for r in _conn.execute("PRAGMA table_info(files)")}
            for col in ("backup", "orig_path"):
                if col not in have:
                    _conn.execute(f"ALTER TABLE files ADD COLUMN {col} TEXT")
            _conn.commit()
        return _conn


def q(sql, args=()):
    with _lock:
        return conn().execute(sql, args).fetchall()


def one(sql, args=()):
    with _lock:
        return conn().execute(sql, args).fetchone()


def ex(sql, args=()):
    with _lock:
        c = conn()
        c.execute(sql, args)
        c.commit()


def update_file(path, **fields):
    fields["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE files SET {cols} WHERE path=?", (*fields.values(), path))


def counts():
    rows = q("SELECT status, COUNT(*) n FROM files GROUP BY status")
    d = {r["status"]: r["n"] for r in rows}
    d["mb_pending"] = one("SELECT COUNT(*) n FROM mb_queue WHERE status='pending'")["n"]
    return d
