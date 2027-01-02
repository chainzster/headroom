"""SQLite persistence for quota readings, library snapshots and directory scans."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    ts    INTEGER NOT NULL,
    used  INTEGER NOT NULL,
    total INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_ts ON readings(ts);

CREATE TABLE IF NOT EXISTS dir_scan (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    ts       INTEGER NOT NULL,
    root     TEXT NOT NULL,
    total    INTEGER NOT NULL,
    duration REAL NOT NULL,
    version  TEXT
);
-- Every directory from the latest scan. path is relative to the scan root
-- ("" is the root itself); nchild counts the sub-directories recorded for it.
-- freeable is what deleting the folder would give back (hard links counted).
CREATE TABLE IF NOT EXISTS dir_tree (
    path     TEXT PRIMARY KEY,
    parent   TEXT,
    bytes    INTEGER NOT NULL,
    nchild   INTEGER NOT NULL,
    freeable INTEGER
);
CREATE INDEX IF NOT EXISTS dir_tree_parent ON dir_tree(parent, bytes DESC);

-- The "what could be freed" report from the latest scan, as JSON.
CREATE TABLE IF NOT EXISTS reclaim (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    json TEXT NOT NULL
);

-- Hourly library split: quota used/total plus Radarr and Sonarr sizes.
-- other is used - movies - tv, clamped at zero. Estimates are never stored.
CREATE TABLE IF NOT EXISTS library_hourly (
    ts     INTEGER PRIMARY KEY,
    used   INTEGER NOT NULL,
    total  INTEGER NOT NULL,
    movies INTEGER NOT NULL,
    tv     INTEGER NOT NULL,
    other  INTEGER NOT NULL,
    music  INTEGER NOT NULL DEFAULT 0,
    downloads INTEGER NOT NULL DEFAULT 0,
    junk   INTEGER NOT NULL DEFAULT 0
);

-- Assembled library payloads the pages read. Sync writes this; requests do not
-- call Tautulli, Sonarr or Radarr.
CREATE TABLE IF NOT EXISTS library_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    payloads   TEXT,
    movies     TEXT,
    series     TEXT,
    synced_at  INTEGER,
    full_at    INTEGER,
    kind       TEXT,
    calls      INTEGER,
    duration   REAL,
    error      TEXT,
    failures   INTEGER NOT NULL DEFAULT 0,
    next_at    INTEGER,
    refresh_at INTEGER,
    hourly_at  INTEGER,
    library_at INTEGER,
    daily_day  TEXT,
    movie_count INTEGER,
    movie_bytes INTEGER,
    series_count INTEGER,
    series_bytes INTEGER,
    history_latest TEXT,
    dirty      TEXT,
    history_cursor INTEGER,
    history_complete INTEGER,
    history_max_id INTEGER,
    history_source TEXT,
    plex_source TEXT,
    view TEXT,
    has_payloads INTEGER NOT NULL DEFAULT 0
);

-- Large library JSON lives apart from the page-state row so a cold page
-- read does not walk the payload, movie and series blobs.
CREATE TABLE IF NOT EXISTS library_blobs (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payloads TEXT,
    movies TEXT,
    series TEXT,
    poster_index TEXT
);

CREATE TABLE IF NOT EXISTS plex_meta (
    rating_key TEXT PRIMARY KEY,
    stamp      TEXT,
    thumb      TEXT,
    json       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plex_history (
    row_id TEXT PRIMARY KEY,
    ts     INTEGER NOT NULL,
    json   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS item_history (
    rating_key TEXT PRIMARY KEY,
    fetched_at INTEGER NOT NULL,
    json       TEXT NOT NULL
);
-- Watcher summaries and play rows, keyed by library item id.
CREATE TABLE IF NOT EXISTS item_watch (
    item_id TEXT PRIMARY KEY,
    json    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replace_jobs (
    item_id TEXT PRIMARY KEY,
    json    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS keeps (
    item_id TEXT PRIMARY KEY,
    kept_at INTEGER,
    kept_by TEXT
);
CREATE TABLE IF NOT EXISTS library_fix_log (
    id   INTEGER PRIMARY KEY,
    ts   INTEGER NOT NULL,
    json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reclaim_log (
    id   INTEGER PRIMARY KEY,
    ts   INTEGER NOT NULL,
    json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plex_history_ts ON plex_history(ts);

-- One row per UTC day after hourly rows pass 30 days. The values are the
-- last hourly snapshot of that day. Daily rows are kept indefinitely.
CREATE TABLE IF NOT EXISTS library_daily (
    day    INTEGER PRIMARY KEY,
    ts     INTEGER NOT NULL,
    used   INTEGER NOT NULL,
    total  INTEGER NOT NULL,
    movies INTEGER NOT NULL,
    tv     INTEGER NOT NULL,
    other  INTEGER NOT NULL,
    music  INTEGER NOT NULL DEFAULT 0,
    downloads INTEGER NOT NULL DEFAULT 0,
    junk   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS passkeys (
    id            TEXT PRIMARY KEY,
    credential_id BLOB NOT NULL UNIQUE,
    public_key    BLOB NOT NULL,
    sign_count    INTEGER NOT NULL DEFAULT 0,
    transports    TEXT NOT NULL DEFAULT '[]',
    name          TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER
);

CREATE TABLE IF NOT EXISTS devices (
    id           TEXT PRIMARY KEY,
    token_hash   TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    user_agent   TEXT NOT NULL DEFAULT '',
    ip           TEXT NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS devices_token_hash ON devices(token_hash);
"""

# Before 1.1 only the top level was stored, in dir_sizes. Drop it and the old
# scan header so a fresh multi-level scan runs shortly after upgrading.
MIGRATE = """
DROP TABLE IF EXISTS dir_sizes;
DELETE FROM dir_scan;
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache_gen = 0
        self._state_cache = None
        self._meta_cache = None
        self._blob_cache = None
        self._poster_index_cache = None
        self._local = threading.local()
        self._conns = []
        self._conns_lock = threading.Lock()
        self._closed = False
        self._ckpt_lock = threading.Lock()
        self._ckpt_running = False
        self._ckpt_pending = False
        self._ckpt_thread: Optional[threading.Thread] = None
        self._write_count = 0
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='dir_sizes'").fetchone()
            db.executescript(SCHEMA)
            if legacy:
                db.executescript(MIGRATE)
            cols = [r[1] for r in db.execute("PRAGMA table_info(dir_tree)")]
            if "freeable" not in cols:
                # 1.1 scans have no freeable figures: rescan soon after upgrading.
                db.execute("ALTER TABLE dir_tree ADD COLUMN freeable INTEGER")
                db.execute("DELETE FROM dir_scan")
            scan_cols = [r[1] for r in db.execute("PRAGMA table_info(dir_scan)")]
            if scan_cols and "version" not in scan_cols:
                # A deploy changes leftover filtering. Drop the cached scan and report.
                db.execute("ALTER TABLE dir_scan ADD COLUMN version TEXT")
                db.execute("DELETE FROM dir_scan")
                db.execute("DELETE FROM reclaim")
                db.execute("DELETE FROM dir_tree")
            state_cols = [r[1] for r in db.execute("PRAGMA table_info(library_state)")]
            for name, decl in (
                ("hourly_at", "INTEGER"), ("library_at", "INTEGER"), ("daily_day", "TEXT"),
                ("movie_count", "INTEGER"), ("movie_bytes", "INTEGER"),
                ("series_count", "INTEGER"), ("series_bytes", "INTEGER"),
                ("history_latest", "TEXT"), ("dirty", "TEXT"),
                ("history_cursor", "INTEGER"), ("history_complete", "INTEGER"),
                ("history_max_id", "INTEGER"), ("history_source", "TEXT"),
                ("plex_source", "TEXT"),
                ("view", "TEXT"),
                ("has_payloads", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in state_cols:
                    db.execute("ALTER TABLE library_state ADD COLUMN %s %s" % (name, decl))
            for table in ("library_hourly", "library_daily"):
                cols = [r[1] for r in db.execute("PRAGMA table_info(%s)" % table)]
                for name in ("music", "downloads", "junk"):
                    if name not in cols:
                        db.execute("ALTER TABLE %s ADD COLUMN %s INTEGER NOT NULL DEFAULT 0" % (table, name))
            # Keep a small copy for pages. The full scan report contains hundreds
            # of thousands of directory timestamps that only scans need.
            db.execute("CREATE TABLE IF NOT EXISTS reclaim_display (id INTEGER PRIMARY KEY CHECK (id = 1), json TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS reclaim_revision (id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO reclaim_revision (id, revision) SELECT 1, 0 WHERE NOT EXISTS (SELECT 1 FROM reclaim_revision WHERE id = 1)")
            for op in ("INSERT", "UPDATE", "DELETE"):
                db.execute(
                    "CREATE TRIGGER IF NOT EXISTS reclaim_display_%s AFTER %s ON reclaim BEGIN "
                    "DELETE FROM reclaim_display; "
                    "UPDATE reclaim_revision SET revision = revision + 1 WHERE id = 1; "
                    "END" % (op.lower(), op)
                )
            self._migrate_library_blobs(db)
            db.execute(
                "CREATE TABLE IF NOT EXISTS library_fix_log ("
                "id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, json TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS reclaim_log ("
                "id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, json TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS push_subscriptions ("
                "id INTEGER PRIMARY KEY, "
                "endpoint TEXT NOT NULL UNIQUE, "
                "p256dh TEXT NOT NULL, "
                "auth TEXT NOT NULL, "
                "label TEXT, "
                "created_at INTEGER NOT NULL, "
                "updated_at INTEGER NOT NULL)"
            )
            db.commit()
            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._ckpt_lock:
            self._closed = True
            self._ckpt_pending = False
            ckpt_thread = self._ckpt_thread
        if ckpt_thread is not None and ckpt_thread.is_alive():
            ckpt_thread.join(timeout=2.0)
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        self._local = threading.local()

    def _schedule_checkpoint(self) -> None:
        with self._ckpt_lock:
            if self._closed:
                return
            if self._ckpt_running:
                self._ckpt_pending = True
                return
            self._ckpt_running = True
            self._ckpt_pending = False
            thread = threading.Thread(
                target=self._run_checkpoint_worker,
                name="headroom-wal-ckpt",
                daemon=True,
            )
            self._ckpt_thread = thread
            thread.start()

    def _run_checkpoint_worker(self) -> None:
        while True:
            conn = None
            try:
                conn = sqlite3.connect(str(self.path), timeout=5)
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA wal_autocheckpoint=0")
                conn.execute("PRAGMA journal_size_limit=16777216")
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            with self._ckpt_lock:
                if self._closed or not self._ckpt_pending:
                    self._ckpt_running = False
                    if threading.current_thread() is self._ckpt_thread:
                        self._ckpt_thread = None
                    return
                self._ckpt_pending = False

    def _get_conn(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is not None:
            return db
        db = sqlite3.connect(str(self.path), timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        mode = db.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA journal_size_limit=16777216")
        self._local.db = db
        with self._conns_lock:
            self._conns.append(db)
        return db

    @contextmanager
    def _connect(self):
        db = self._get_conn()
        committed = False
        try:
            yield db
            if db.in_transaction:
                db.commit()
                committed = True
        except Exception:
            if db.in_transaction:
                try:
                    db.rollback()
                except Exception:
                    pass
            raise
        if committed:
            schedule = False
            with self._ckpt_lock:
                self._write_count += 1
                if self._write_count >= 100:
                    self._write_count = 0
                    schedule = True
            if schedule:
                self._schedule_checkpoint()

    # -- readings -----------------------------------------------------------

    def add_reading(self, used: int, total: int, ts: Optional[int] = None) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO readings (ts, used, total) VALUES (?, ?, ?)",
                       (int(ts or time.time()), used, total))

    def latest_reading(self) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT ts, used, total FROM readings ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        return {"ts": row[0], "used": row[1], "total": row[2]} if row else None

    def reading_near(self, ts: int) -> Optional[Dict]:
        """The first reading at or after `ts` (used for change-over-time)."""
        with self._connect() as db:
            row = db.execute(
                "SELECT ts, used, total FROM readings WHERE ts >= ? ORDER BY ts LIMIT 1",
                (ts,),
            ).fetchone()
        return {"ts": row[0], "used": row[1], "total": row[2]} if row else None

    def history(self, since: int, max_points: int = 400) -> List[Tuple[int, int, int]]:
        """Readings since `since`, bucketed so at most ~max_points are returned.

        Each bucket keeps its peak usage, so short spikes stay visible.
        """
        now = int(time.time())
        with self._connect() as db:
            first = db.execute("SELECT MIN(ts) FROM readings WHERE ts >= ?",
                               (since,)).fetchone()[0]
            if first is None:
                return []
            bucket = max(1, (now - first) // max_points + 1)
            rows = db.execute(
                "SELECT MAX(ts), MAX(used), MAX(total) FROM readings WHERE ts >= ? "
                "GROUP BY ts / ? ORDER BY 1",
                (since, bucket),
            ).fetchall()
        return [tuple(r) for r in rows]

    def prune(self, retention_days: int) -> int:
        cutoff = int(time.time()) - retention_days * 86400
        with self._lock, self._connect() as db:
            return db.execute("DELETE FROM readings WHERE ts < ?", (cutoff,)).rowcount

    def reading_at_or_before(self, ts: int) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT ts, used, total FROM readings WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                (int(ts),),
            ).fetchone()
        return {"ts": row[0], "used": row[1], "total": row[2]} if row else None

    # -- library snapshots --------------------------------------------------

    def add_library_hourly(self, ts: int, used: int, total: int,
                           movies: int, tv: int, other: int, music: int = 0,
                           downloads: int = 0, junk: int = 0) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO library_hourly "
                "(ts, used, total, movies, tv, other, music, downloads, junk) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(ts), int(used), int(total), int(movies), int(tv), int(other),
                 int(music), int(downloads), int(junk)),
            )

    def latest_library_hourly(self) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT ts, used, total, movies, tv, other, music, downloads, junk FROM library_hourly "
                "ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        return _library_row(row) if row else None

    def library_hourly_since(self, since: int) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT ts, used, total, movies, tv, other, music, downloads, junk FROM library_hourly "
                "WHERE ts >= ? ORDER BY ts",
                (int(since),),
            ).fetchall()
        return [_library_row(row) for row in rows]

    def library_hourly_all(self) -> List[Dict]:
        return self.library_hourly_since(0)

    def library_daily_since(self, since: int) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT ts, used, total, movies, tv, other, day, music, downloads, junk FROM library_daily "
                "WHERE day >= ? ORDER BY day",
                (int(since),),
            ).fetchall()
        out = []
        for row in rows:
            item = _library_row(row[:6] + (row[7], row[8], row[9]))
            item["day"] = row[6]
            out.append(item)
        return out

    def library_daily_all(self) -> List[Dict]:
        return self.library_daily_since(0)

    def replace_library_split(self, table: str, key: int, split: Dict) -> None:
        if table not in ("library_hourly", "library_daily"):
            raise ValueError(table)
        column = "ts" if table == "library_hourly" else "day"
        with self._lock, self._connect() as db:
            db.execute(
                "UPDATE %s SET movies = ?, tv = ?, music = ?, other = ?, downloads = ?, junk = ? "
                "WHERE %s = ?" % (table, column),
                (int(split["movies"]), int(split["tv"]), int(split["music"]), int(split["other"]),
                 int(split["downloads"]), int(split["junk"]), int(key)),
            )

    def schema_version(self) -> int:
        with self._connect() as db:
            row = db.execute("PRAGMA user_version").fetchone()
        return int(row[0] if row else 0)

    def set_schema_version(self, version: int) -> None:
        with self._lock, self._connect() as db:
            db.execute("PRAGMA user_version = %d" % int(version))

    def first_library_ts(self) -> Optional[int]:
        with self._connect() as db:
            hourly = db.execute("SELECT MIN(ts) FROM library_hourly").fetchone()[0]
            daily = db.execute("SELECT MIN(ts) FROM library_daily").fetchone()[0]
        stamps = [int(value) for value in (hourly, daily) if value is not None]
        return min(stamps) if stamps else None

    def library_hourly_days_before(self, day_start: int) -> List[int]:
        """UTC midnights that still have hourly rows and start before `day_start`."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT ts - (ts % 86400) FROM library_hourly "
                "WHERE ts < ? ORDER BY 1",
                (int(day_start),),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def rollup_library_day(self, day: int) -> Optional[Dict]:
        """Replace one UTC day's hourly rows with that day's last snapshot."""
        start = int(day)
        end = start + 86400
        with self._lock, self._connect() as db:
            row = db.execute(
                "SELECT ts, used, total, movies, tv, other, music, downloads, junk FROM library_hourly "
                "WHERE ts >= ? AND ts < ? ORDER BY ts DESC LIMIT 1",
                (start, end),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "INSERT OR REPLACE INTO library_daily "
                "(day, ts, used, total, movies, tv, other, music, downloads, junk) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (start, row[0], row[1], row[2], row[3], row[4], row[5],
                 row[6] if len(row) > 6 else 0,
                 row[7] if len(row) > 7 else 0,
                 row[8] if len(row) > 8 else 0),
            )
            db.execute("DELETE FROM library_hourly WHERE ts >= ? AND ts < ?", (start, end))
        item = _library_row(row)
        item["day"] = start
        return item

    # -- library sync cache -------------------------------------------------

    def _migrate_library_blobs(self, db) -> None:
        """Move payload blobs off the page-state row. Safe to run on every open."""
        db.execute(
            "CREATE TABLE IF NOT EXISTS library_blobs ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), payloads TEXT, movies TEXT, "
            "series TEXT, poster_index TEXT)"
        )
        cols = [r[1] for r in db.execute("PRAGMA table_info(library_state)")]
        if "has_payloads" not in cols:
            db.execute("ALTER TABLE library_state ADD COLUMN has_payloads INTEGER NOT NULL DEFAULT 0")
        row = db.execute(
            "SELECT payloads, movies, series FROM library_state WHERE id = 1"
        ).fetchone()
        if row and any(row):
            existing = db.execute("SELECT id FROM library_blobs WHERE id = 1").fetchone()
            if not existing:
                db.execute(
                    "INSERT INTO library_blobs (id, payloads, movies, series) VALUES (1, ?, ?, ?)",
                    (row[0], row[1], row[2]),
                )
            db.execute(
                "UPDATE library_state SET payloads = NULL, movies = NULL, series = NULL, "
                "has_payloads = ? WHERE id = 1",
                (1 if row[0] else 0,),
            )
            return
        flag = db.execute("SELECT has_payloads FROM library_state WHERE id = 1").fetchone()
        if flag and not flag[0]:
            blob = db.execute(
                "SELECT 1 FROM library_blobs WHERE id = 1 AND payloads IS NOT NULL"
            ).fetchone()
            if blob:
                db.execute("UPDATE library_state SET has_payloads = 1 WHERE id = 1")

    def _clear_library_cache(self) -> None:
        with self._cache_lock:
            self._cache_gen += 1
            self._state_cache = None
            self._meta_cache = None
            self._blob_cache = None
            self._poster_index_cache = None

    def _read_blobs(self) -> Dict:
        with self._cache_lock:
            if self._blob_cache is not None:
                return self._blob_cache
            gen = self._cache_gen
        with self._connect() as db:
            row = db.execute(
                "SELECT payloads, movies, series, poster_index FROM library_blobs WHERE id = 1"
            ).fetchone()
        blobs = {
            "payloads": json.loads(row[0]) if row and row[0] else None,
            "movies": json.loads(row[1]) if row and row[1] else None,
            "series": json.loads(row[2]) if row and row[2] else None,
            "poster_index": json.loads(row[3]) if row and row[3] else None,
        }
        with self._cache_lock:
            if self._cache_gen == gen:
                self._blob_cache = blobs
                self._poster_index_cache = blobs.get("poster_index")
        return blobs

    def poster_index(self) -> Optional[Dict]:
        with self._cache_lock:
            if self._poster_index_cache is not None:
                return self._poster_index_cache
            blobs = self._blob_cache
            gen = self._cache_gen
        if blobs is not None:
            return blobs.get("poster_index")
        with self._connect() as db:
            row = db.execute("SELECT poster_index FROM library_blobs WHERE id = 1").fetchone()
        if not row or not row[0]:
            return None
        parsed = json.loads(row[0])
        with self._cache_lock:
            if self._cache_gen == gen:
                self._poster_index_cache = parsed
        return parsed

    def library_state(self) -> Optional[Dict]:
        with self._cache_lock:
            if self._state_cache is not None:
                return dict(self._state_cache)
            gen = self._cache_gen
        meta = self.library_meta()
        if meta is None:
            blobs = self._read_blobs()
            if not any(blobs.get(key) is not None for key in ("payloads", "movies", "series")):
                return None
            meta = self._empty_library_state()
        blobs = self._read_blobs()
        state = dict(meta)
        state["payloads"] = blobs.get("payloads")
        state["movies"] = blobs.get("movies")
        state["series"] = blobs.get("series")
        state["poster_index"] = blobs.get("poster_index")
        state["has_payloads"] = state.get("payloads") is not None or bool(state.get("has_payloads"))
        with self._cache_lock:
            if self._cache_gen == gen:
                self._state_cache = state
        return dict(state)

    def _read_meta_unlocked(self, db: sqlite3.Connection) -> Optional[Dict]:
        row = db.execute(
            "SELECT has_payloads, synced_at, full_at, kind, calls, "
            "duration, error, failures, next_at, refresh_at, hourly_at, library_at, "
            "daily_day, movie_count, movie_bytes, series_count, series_bytes, "
            "history_latest, dirty, history_cursor, history_complete, "
            "history_max_id, history_source, plex_source, view "
            "FROM library_state WHERE id = 1"
        ).fetchone()
        if not row:
            return None
        return {
            "payloads": None, "movies": None, "series": None,
            "has_payloads": bool(row[0]),
            "synced_at": row[1], "full_at": row[2], "kind": row[3],
            "calls": row[4], "duration": row[5], "error": row[6],
            "failures": row[7] or 0, "next_at": row[8], "refresh_at": row[9],
            "hourly_at": row[10], "library_at": row[11], "daily_day": row[12],
            "movie_count": row[13], "movie_bytes": row[14],
            "series_count": row[15], "series_bytes": row[16],
            "history_latest": row[17], "dirty": row[18],
            "history_cursor": row[19], "history_complete": row[20],
            "history_max_id": row[21], "history_source": row[22], "plex_source": row[23],
            "view": json.loads(row[24]) if row[24] else None,
        }

    def library_meta(self) -> Optional[Dict]:
        """Library state without the payloads, movies and series blobs."""
        with self._cache_lock:
            if self._meta_cache is not None:
                return dict(self._meta_cache)
            if self._state_cache is not None:
                state = dict(self._state_cache)
                state["has_payloads"] = state.get("payloads") is not None or bool(state.get("has_payloads"))
                state["payloads"] = None
                state["movies"] = None
                state["series"] = None
                self._meta_cache = state
                return dict(state)
            gen = self._cache_gen
        with self._connect() as db:
            state = self._read_meta_unlocked(db)
        if state is None:
            return None
        with self._cache_lock:
            if self._cache_gen == gen:
                self._meta_cache = state
        return dict(state)

    def _empty_library_state(self) -> Dict:
        return {
            "payloads": None, "movies": None, "series": None, "synced_at": None,
            "full_at": None, "kind": None, "calls": None, "duration": None,
            "error": None, "failures": 0, "next_at": None, "refresh_at": None,
            "hourly_at": None, "library_at": None, "daily_day": None,
            "movie_count": None, "movie_bytes": None, "series_count": None,
            "series_bytes": None, "history_latest": None, "dirty": None,
            "history_cursor": 0, "history_complete": 0,
            "history_max_id": 0, "history_source": None, "plex_source": None,
            "view": None, "has_payloads": 0, "poster_index": None,
        }

    _LIBRARY_STATE_COLS = frozenset({
        "synced_at", "full_at", "kind", "calls", "duration", "error", "failures",
        "next_at", "refresh_at", "hourly_at", "library_at", "daily_day",
        "movie_count", "movie_bytes", "series_count", "series_bytes",
        "history_latest", "dirty", "history_cursor", "history_complete",
        "history_max_id", "history_source", "plex_source", "view", "has_payloads",
    })
    _LIBRARY_INT_COLS = frozenset({
        "failures", "history_cursor", "history_complete", "history_max_id", "has_payloads",
    })

    def save_library_state(self, **fields) -> None:
        # Serialize all JSON payloads and view outside self._lock so concurrent
        # readers/writers (login, keep, swaps) never stall behind multi-MB dumps.
        blob_updates = {}
        for key in ("payloads", "movies", "series", "poster_index"):
            if key in fields:
                blob_updates[key] = fields.pop(key)
        if ("poster_index" not in blob_updates
                and any(k in blob_updates for k in ("payloads", "movies", "series"))):
            blob_updates["poster_index"] = None
        serialized_blobs = {
            key: (json.dumps(val) if val is not None else None)
            for key, val in blob_updates.items()
        }
        meta_updates = {}
        for key, val in fields.items():
            if key not in self._LIBRARY_STATE_COLS:
                continue
            if key == "view":
                meta_updates[key] = json.dumps(val) if val is not None else None
            elif key in self._LIBRARY_INT_COLS:
                meta_updates[key] = int(val or 0)
            else:
                meta_updates[key] = val
        if "payloads" in blob_updates:
            meta_updates["has_payloads"] = 1 if blob_updates["payloads"] is not None else 0

        with self._lock, self._connect() as db:
            exists = db.execute("SELECT 1 FROM library_state WHERE id = 1").fetchone()
            if exists:
                if meta_updates:
                    cols = sorted(meta_updates.keys())
                    sql = "UPDATE library_state SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = 1"
                    db.execute(sql, [meta_updates[c] for c in cols])
            else:
                current = self._empty_library_state()
                current.update(meta_updates)
                db.execute(
                    "INSERT OR REPLACE INTO library_state "
                    "(id, payloads, movies, series, synced_at, full_at, kind, calls, "
                    "duration, error, failures, next_at, refresh_at, hourly_at, library_at, "
                    "daily_day, movie_count, movie_bytes, series_count, series_bytes, "
                    "history_latest, dirty, history_cursor, history_complete, "
                    "history_max_id, history_source, plex_source, view, has_payloads) "
                    "VALUES (1, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        current["synced_at"], current["full_at"], current["kind"],
                        current["calls"], current["duration"], current["error"],
                        int(current["failures"] or 0), current["next_at"], current["refresh_at"],
                        current.get("hourly_at"), current.get("library_at"), current.get("daily_day"),
                        current.get("movie_count"), current.get("movie_bytes"),
                        current.get("series_count"), current.get("series_bytes"),
                        current.get("history_latest"), current.get("dirty"),
                        int(current.get("history_cursor") or 0),
                        int(current.get("history_complete") or 0),
                        int(current.get("history_max_id") or 0),
                        current.get("history_source"), current.get("plex_source"),
                        current.get("view"),
                        int(current.get("has_payloads") or 0),
                    ),
                )
            if serialized_blobs:
                db.execute("INSERT OR IGNORE INTO library_blobs (id) VALUES (1)")
                cols = [c for c in ("payloads", "movies", "series", "poster_index") if c in serialized_blobs]
                sql = "UPDATE library_blobs SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = 1"
                db.execute(sql, [serialized_blobs[c] for c in cols])
            db.commit()
            self._clear_library_cache()

        if blob_updates or "view" in meta_updates:
            self._schedule_checkpoint()

    def plex_meta(self, rating_key: str) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT stamp, thumb, json FROM plex_meta WHERE rating_key = ?",
                (str(rating_key),),
            ).fetchone()
        if not row:
            return None
        return {"stamp": row[0], "thumb": row[1], "meta": json.loads(row[2])}

    def save_plex_meta(self, rating_key: str, stamp: str, thumb: str, meta: Dict) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO plex_meta (rating_key, stamp, thumb, json) "
                "VALUES (?, ?, ?, ?)",
                (str(rating_key), stamp or "", thumb or "", json.dumps(meta)),
            )

    def history_ids(self) -> set:
        with self._connect() as db:
            rows = db.execute("SELECT row_id FROM plex_history").fetchall()
        return {row[0] for row in rows}

    def history_needs_guid(self) -> bool:
        with self._connect() as db:
            rows = db.execute("SELECT json FROM plex_history LIMIT 40").fetchall()
        for raw in rows:
            item = json.loads(raw[0])
            if "guid" not in item and "grandparent_guid" not in item:
                return True
        return False

    def history_needs_progress(self) -> bool:
        with self._connect() as db:
            try:
                row = db.execute(
                    "SELECT 1 FROM plex_history "
                    "WHERE (json_extract(json, '$.percent_complete') IS NULL "
                    "       OR json_extract(json, '$.percent_complete') = '') "
                    "AND (json_extract(json, '$.view_offset') IS NULL "
                    "     OR json_extract(json, '$.view_offset') = '' "
                    "     OR json_extract(json, '$.duration') IS NULL "
                    "     OR json_extract(json, '$.duration') = '') "
                    "LIMIT 1"
                ).fetchone()
                return row is not None
            except sqlite3.OperationalError:
                rows = db.execute("SELECT json FROM plex_history").fetchall()
        for raw in rows:
            item = json.loads(raw[0])
            percent = item.get("percent_complete")
            if percent not in (None, ""):
                continue
            if item.get("view_offset") in (None, "") or item.get("duration") in (None, ""):
                return True
        return False

    def history_latest_key(self) -> str:
        with self._connect() as db:
            row = db.execute(
                "SELECT json FROM plex_history ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        if not row:
            return ""
        item = json.loads(row[0])
        if item.get("id") not in (None, ""):
            return "id:%s" % item["id"]
        if item.get("row_id") not in (None, ""):
            return "row:%s" % item["row_id"]
        return "d:%s:%s:%s" % (item.get("date") or 0, item.get("rating_key") or "",
                               item.get("user") or item.get("friendly_name") or "")

    def history_rows(self) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute("SELECT json FROM plex_history ORDER BY ts DESC").fetchall()
        return [json.loads(row[0]) for row in rows]

    def replace_history(self, rows: List[Dict]) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM plex_history")
            db.executemany(
                "INSERT OR REPLACE INTO plex_history (row_id, ts, json) VALUES (?, ?, ?)",
                ((_history_id(row), int(row.get("date") or 0), json.dumps(row)) for row in rows),
            )
        self._schedule_checkpoint()

    def replace_jobs(self) -> Dict[str, Dict]:
        with self._connect() as db:
            rows = db.execute("SELECT item_id, json FROM replace_jobs").fetchall()
        return {row[0]: json.loads(row[1]) for row in rows}

    def add_fix_log(self, row: Dict) -> None:
        entry = dict(row or {})
        ts = int(entry.get("ts") or 0) or int(time.time())
        entry["ts"] = ts
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO library_fix_log (ts, json) VALUES (?, ?)",
                (ts, json.dumps(entry)),
            )

    def _setting_unlocked(self, db: sqlite3.Connection, key: str, default=None):
        row = db.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def _save_setting_unlocked(self, db: sqlite3.Connection, key: str, value) -> None:
        db.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            (key, json.dumps(value)),
        )

    def fix_resolved(self) -> Dict[str, int]:
        raw = self.setting("fixes_resolved", {})
        if not isinstance(raw, dict):
            return {}
        return {str(k): int(v or 0) for k, v in raw.items()}

    def mark_fix_resolved(self, item_id: str, synced_at: int) -> None:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "fixes_resolved", {})
            current = {str(k): int(v or 0) for k, v in raw.items()} if isinstance(raw, dict) else {}
            current[str(item_id)] = int(synced_at or 0)
            self._save_setting_unlocked(db, "fixes_resolved", current)

    def prune_fix_resolved(self, synced_at: int) -> None:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "fixes_resolved", {})
            current = {str(k): int(v or 0) for k, v in raw.items()} if isinstance(raw, dict) else {}
            kept = {k: v for k, v in current.items() if v >= int(synced_at or 0)}
            if len(kept) != len(current):
                self._save_setting_unlocked(db, "fixes_resolved", kept)

    def fix_matches(self) -> Dict[str, Dict]:
        raw = self.setting("fixes_matches", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def set_fix_match(self, item_id: str, data: Optional[Dict]) -> Dict[str, Dict]:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "fixes_matches", {})
            current = dict(raw) if isinstance(raw, dict) else {}
            if data is None:
                current.pop(str(item_id), None)
            else:
                current[str(item_id)] = dict(data)
            self._save_setting_unlocked(db, "fixes_matches", current)
            return current

    def fix_ignored(self) -> Dict[str, Dict]:
        raw = self.setting("fixes_ignored", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def set_fix_ignored(self, item_id: str, item: Optional[Dict]) -> Dict[str, Dict]:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "fixes_ignored", {})
            current = dict(raw) if isinstance(raw, dict) else {}
            if item is None:
                current.pop(str(item_id), None)
            else:
                current[str(item_id)] = dict(item)
            self._save_setting_unlocked(db, "fixes_ignored", current)
            return current

    def swap_ignored(self) -> Dict[str, Dict]:
        raw = self.setting("swaps_ignored", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def set_swap_ignored(self, item_id: str, item: Optional[Dict]) -> Dict[str, Dict]:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "swaps_ignored", {})
            current = dict(raw) if isinstance(raw, dict) else {}
            if item is None:
                current.pop(str(item_id), None)
            else:
                current[str(item_id)] = dict(item)
            self._save_setting_unlocked(db, "swaps_ignored", current)
            return current

    def keep_meta(self) -> Dict[str, Dict]:
        raw = self.setting("keep_meta", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def set_keep_meta(self, item_id: str, meta: Optional[Dict]) -> Dict[str, Dict]:
        with self._lock, self._connect() as db:
            raw = self._setting_unlocked(db, "keep_meta", {})
            current = dict(raw) if isinstance(raw, dict) else {}
            if meta is None:
                current.pop(str(item_id), None)
            else:
                current[str(item_id)] = dict(meta)
            self._save_setting_unlocked(db, "keep_meta", current)
            return current

    def fix_lookup_cache(self) -> Dict[str, Dict]:
        raw = self.setting("fixes_lookup_cache", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def save_fix_lookup_cache(self, cache: Dict[str, Dict]) -> None:
        self.save_setting("fixes_lookup_cache", dict(cache or {}))

    def add_reclaim_log(self, row: Dict) -> None:
        entry = dict(row or {})
        ts = int(entry.get("ts") or 0) or int(time.time())
        entry["ts"] = ts
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO reclaim_log (ts, json) VALUES (?, ?)",
                (ts, json.dumps(entry)),
            )

    def reclaim_log(self, limit: Optional[int] = 100) -> List[Dict]:
        with self._connect() as db:
            if limit is None:
                rows = db.execute("SELECT id, json FROM reclaim_log ORDER BY id DESC").fetchall()
            else:
                rows = db.execute(
                    "SELECT id, json FROM reclaim_log ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        out: List[Dict] = []
        for row in rows:
            entry = json.loads(row[1])
            if isinstance(entry, dict):
                entry["log_id"] = int(row[0])
                out.append(entry)
        return out

    def reclaim_log_one(self, log_id: int) -> Optional[Dict]:
        try:
            rid = int(log_id)
        except (TypeError, ValueError):
            return None
        with self._connect() as db:
            row = db.execute("SELECT id, json FROM reclaim_log WHERE id = ?", (rid,)).fetchone()
        if not row:
            return None
        entry = json.loads(row[1])
        if not isinstance(entry, dict):
            return None
        entry["log_id"] = int(row[0])
        return entry

    def fix_log(self, limit: Optional[int] = 40) -> List[Dict]:
        with self._connect() as db:
            if limit is None:
                rows = db.execute("SELECT json FROM library_fix_log ORDER BY id DESC").fetchall()
            else:
                rows = db.execute(
                    "SELECT json FROM library_fix_log ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def keep_rows(self) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT item_id, kept_at, kept_by FROM keeps ORDER BY item_id"
            ).fetchall()
        return [{"id": row[0], "kept_at": row[1], "kept_by": row[2]} for row in rows]

    def replace_keeps(self, rows: List[Dict]) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM keeps")
            db.executemany(
                "INSERT INTO keeps (item_id, kept_at, kept_by) VALUES (?, ?, ?)",
                [(str(row["id"]), row.get("kept_at"), row.get("kept_by")) for row in rows],
            )

    def save_replace_job(self, item_id: str, job: Dict) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO replace_jobs (item_id, json) VALUES (?, ?)",
                (str(item_id), json.dumps(job)),
            )

    def item_watch(self, item_id: str) -> Optional[List]:
        with self._connect() as db:
            row = db.execute(
                "SELECT json FROM item_watch WHERE item_id = ?",
                (str(item_id),),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0])

    def item_watch_ready(self) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM item_watch LIMIT 1").fetchone()
        return bool(row)

    def replace_item_watch(self, rows: Dict[str, List]) -> None:
        encoded = [
            (str(item_id), json.dumps(watchers))
            for item_id, watchers in (rows or {}).items()
        ]
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM item_watch")
            db.executemany(
                "INSERT INTO item_watch (item_id, json) VALUES (?, ?)",
                encoded,
            )
        self._schedule_checkpoint()

    def item_history(self, rating_key: str) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT fetched_at, json FROM item_history WHERE rating_key = ?",
                (str(rating_key),),
            ).fetchone()
        if not row:
            return None
        return {"fetched_at": row[0], "rows": json.loads(row[1])}

    def save_item_history(self, rating_key: str, rows: List[Dict], fetched_at: Optional[int] = None) -> None:
        encoded = json.dumps(rows)
        stamp = int(fetched_at or time.time())
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO item_history (rating_key, fetched_at, json) VALUES (?, ?, ?)",
                (str(rating_key), stamp, encoded),
            )

    def add_history(self, rows: List[Dict]) -> None:
        if not rows:
            return
        encoded = [
            (_history_id(row), int(row.get("date") or 0), json.dumps(row))
            for row in rows
        ]
        with self._lock, self._connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO plex_history (row_id, ts, json) VALUES (?, ?, ?)",
                encoded,
            )
        self._schedule_checkpoint()

    # -- directory scans ----------------------------------------------------

    def save_scan(self, root: str, total: int, entries: List[Tuple],
                  duration: float, freeable: Optional[int] = None,
                  report: Optional[Dict] = None) -> None:
        """Replace the stored scan.

        `entries` are (relative path, bytes) or (relative path, bytes,
        freeable bytes). `report` is the reclaim report shown on the page.
        """
        rows = {"": [None, total, 0, freeable]}
        for entry in entries:
            path, size = entry[0], entry[1]
            rows[path] = [path.rpartition("/")[0], size, 0,
                          entry[2] if len(entry) > 2 else None]
        for path, row in rows.items():
            if row[0] is not None and row[0] in rows:
                rows[row[0]][2] += 1
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM dir_tree")
            db.executemany(
                "INSERT INTO dir_tree (path, parent, bytes, nchild, freeable) "
                "VALUES (?, ?, ?, ?, ?)",
                ((p, r[0], r[1], r[2], r[3]) for p, r in rows.items()),
            )
            db.execute("DELETE FROM reclaim")
            if report is not None:
                db.execute("INSERT INTO reclaim (id, json) VALUES (1, ?)",
                           (json.dumps(report),))
                db.execute("INSERT OR REPLACE INTO reclaim_display (id, json) VALUES (1, ?)",
                           (json.dumps(self._display_part(report)),))
            from . import scan_cache_version
            db.execute(
                "INSERT OR REPLACE INTO dir_scan (id, ts, root, total, duration, version) "
                "VALUES (1, ?, ?, ?, ?, ?)",
                (int(time.time()), root, total, duration, scan_cache_version()),
            )
        self._schedule_checkpoint()

    def scan_info(self) -> Optional[Dict]:
        with self._connect() as db:
            head = db.execute("SELECT ts, root, total, duration, version FROM dir_scan").fetchone()
        if not head:
            return None
        return {"ts": head[0], "root": head[1], "total": head[2],
                "duration": round(head[3], 1), "version": head[4]}

    def clear_scan(self) -> None:
        """Drop the cached directory scan and the leftover report built from it."""
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM dir_scan")
            db.execute("DELETE FROM dir_tree")
            db.execute("DELETE FROM reclaim")

    def reclaim_report(self) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute("SELECT json FROM reclaim").fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _display_part(report: Dict) -> Dict:
        return {key: value for key, value in report.items() if key not in ("mtimes", "subtrees")}

    def display_reclaim_report(self) -> Optional[Dict]:
        """Report data needed by the library UI, without incremental-scan caches."""
        with self._connect() as db:
            row = db.execute("SELECT json FROM reclaim_display WHERE id = 1").fetchone()
            if row:
                return json.loads(row[0])
            db.execute("BEGIN")
            revision = db.execute("SELECT revision FROM reclaim_revision WHERE id = 1").fetchone()[0]
            row = db.execute("SELECT json FROM reclaim WHERE id = 1").fetchone()
        if not row:
            return None
        report = self._display_part(json.loads(row[0]))
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT revision FROM reclaim_revision WHERE id = 1").fetchone()[0]
                if current == revision:
                    db.execute("INSERT OR REPLACE INTO reclaim_display (id, json) VALUES (1, ?)",
                               (json.dumps(report),))
        except sqlite3.OperationalError:
            # Returning the report is still safe if the cache cannot be stored yet.
            pass
        return report

    def scan_previous(self) -> Optional[Dict]:
        """Directory mtimes and subtree totals from the last scan, for a cheap rescan."""
        report = self.reclaim_report() or {}
        subtrees = report.get("subtrees") or {}
        if not subtrees:
            return None
        dirs = {}
        for rel, row in subtrees.items():
            if not isinstance(row, (list, tuple)) or len(row) < 4:
                continue
            dirs[rel] = {
                "bytes": int(row[0] or 0),
                "freeable": int(row[1] or 0),
                "size": int(row[2] or 0),
                "mtime": int(row[3] or 0),
                "links": bool(row[4]) if len(row) > 4 else True,
            }
        return {"dirs": dirs, "videos": report.get("videos") or []}

    def dir_listing(self, path: str, limit: int) -> Optional[Dict]:
        """The largest sub-directories of `path` (relative to the scan root).

        Returns None if `path` wasn't recorded by the latest scan. Space not
        accounted for by sub-directories is reported as `loose` (files
        directly in `path`); sub-directories beyond `limit` are summed into
        `rest`.
        """
        with self._connect() as db:
            node = db.execute("SELECT bytes, nchild, freeable FROM dir_tree WHERE path = ?",
                              (path,)).fetchone()
            if not node:
                return None
            rows = db.execute(
                "SELECT path, bytes, nchild, freeable FROM dir_tree WHERE parent = ? "
                "ORDER BY bytes DESC LIMIT ?", (path, limit),
            ).fetchall()
            count, child_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM dir_tree WHERE parent = ?",
                (path,),
            ).fetchone()
        shown = sum(r[1] for r in rows)
        return {
            "path": path,
            "bytes": node[0],
            "freeable": node[2],
            "directories": [
                {"name": p.rpartition("/")[2], "path": p, "bytes": b,
                 "freeable": f, "expandable": n > 0}
                for p, b, n, f in rows
            ],
            "loose": max(node[0] - child_bytes, 0),
            "rest": {"count": count - len(rows), "bytes": child_bytes - shown},
        }


    def setting(self, key: str, default=None):
        with self._connect() as db:
            row = db.execute(
                "SELECT value FROM app_settings WHERE key = ?", (str(key),)
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def save_setting(self, key: str, value) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                (str(key), json.dumps(value)),
            )

    def list_push_subscriptions(self) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, endpoint, p256dh, auth, label, created_at, updated_at "
                "FROM push_subscriptions ORDER BY id"
            ).fetchall()
        return [
            {"id": int(row[0]), "endpoint": row[1], "p256dh": row[2], "auth": row[3],
             "label": row[4] or "", "created_at": int(row[5]), "updated_at": int(row[6])}
            for row in rows
        ]

    def save_push_subscription(self, endpoint: str, p256dh: str, auth: str, label: str = "") -> None:
        now = int(time.time())
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO push_subscriptions (endpoint, p256dh, auth, label, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth, "
                "label = excluded.label, updated_at = excluded.updated_at",
                (endpoint, p256dh, auth, label, now, now),
            )
            db.execute(
                "DELETE FROM push_subscriptions WHERE id NOT IN ("
                "SELECT id FROM push_subscriptions ORDER BY updated_at DESC, id DESC LIMIT 20)"
            )

    def delete_push_subscription(self, endpoint: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def delete_push_subscription_id(self, sub_id: int) -> Optional[str]:
        with self._lock, self._connect() as db:
            row = db.execute(
                "SELECT endpoint FROM push_subscriptions WHERE id = ?", (int(sub_id),)
            ).fetchone()
            if not row:
                return None
            db.execute("DELETE FROM push_subscriptions WHERE id = ?", (int(sub_id),))
            return row[0]



    # ---- Passkeys (WebAuthn credentials) ----

    def add_passkey(
        self,
        credential_id: bytes,
        public_key: bytes,
        sign_count: int = 0,
        transports: Optional[List[str]] = None,
        name: str = "Passkey",
        now: Optional[int] = None,
    ) -> Dict:
        import secrets as _secrets
        pk_id = _secrets.token_hex(8)
        ts = int(time.time()) if now is None else int(now)
        clean_name = (name or "Passkey").strip()[:60] or "Passkey"
        clean_transports = [str(t) for t in (transports or []) if t]
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO passkeys "
                "(id, credential_id, public_key, sign_count, transports, name, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (pk_id, sqlite3.Binary(bytes(credential_id)), sqlite3.Binary(bytes(public_key)),
                 int(sign_count), json.dumps(clean_transports), clean_name, ts),
            )
        return {
            "id": pk_id,
            "credential_id": bytes(credential_id),
            "public_key": bytes(public_key),
            "sign_count": int(sign_count),
            "transports": clean_transports,
            "name": clean_name,
            "created_at": ts,
            "last_used_at": None,
        }

    def list_passkeys(self) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, credential_id, public_key, sign_count, transports, name, created_at, last_used_at "
                "FROM passkeys ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [_passkey_row(r) for r in rows]

    def passkey_count(self) -> int:
        with self._connect() as db:
            row = db.execute("SELECT COUNT(*) FROM passkeys").fetchone()
        return int(row[0]) if row else 0

    def get_passkey(self, passkey_id: str) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT id, credential_id, public_key, sign_count, transports, name, created_at, last_used_at "
                "FROM passkeys WHERE id = ?",
                (str(passkey_id),),
            ).fetchone()
        return _passkey_row(row) if row else None

    def get_passkey_by_credential_id(self, credential_id: bytes) -> Optional[Dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT id, credential_id, public_key, sign_count, transports, name, created_at, last_used_at "
                "FROM passkeys WHERE credential_id = ?",
                (sqlite3.Binary(bytes(credential_id)),),
            ).fetchone()
        return _passkey_row(row) if row else None

    def update_passkey_usage(self, credential_id: bytes, sign_count: int, now: Optional[int] = None) -> None:
        ts = int(time.time()) if now is None else int(now)
        with self._lock, self._connect() as db:
            db.execute(
                "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
                (int(sign_count), ts, sqlite3.Binary(bytes(credential_id))),
            )

    def rename_passkey(self, passkey_id: str, name: str) -> bool:
        clean_name = (name or "").strip()[:60]
        if not clean_name:
            return False
        with self._lock, self._connect() as db:
            cur = db.execute(
                "UPDATE passkeys SET name = ? WHERE id = ?",
                (clean_name, str(passkey_id)),
            )
            return cur.rowcount > 0

    def delete_passkey(self, passkey_id: str) -> bool:
        with self._lock, self._connect() as db:
            cur = db.execute("DELETE FROM passkeys WHERE id = ?", (str(passkey_id),))
            return cur.rowcount > 0

    # ---- Signed-in devices (persistent session tokens) ----

    def create_device(
        self,
        token_hash: str,
        name: str,
        user_agent: str = "",
        ip: str = "",
        now: Optional[int] = None,
    ) -> Dict:
        import secrets as _secrets
        dev_id = _secrets.token_hex(8)
        ts = int(time.time()) if now is None else int(now)
        clean_name = (name or "Browser").strip()[:60] or "Browser"
        ua = (user_agent or "")[:300]
        clean_ip = (ip or "")[:64]
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO devices (id, token_hash, name, user_agent, ip, created_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (dev_id, token_hash, clean_name, ua, clean_ip, ts, ts),
            )
        return {
            "id": dev_id,
            "token_hash": token_hash,
            "name": clean_name,
            "user_agent": ua,
            "ip": clean_ip,
            "created_at": ts,
            "last_seen_at": ts,
        }

    def get_device_by_token_hash(self, token_hash: str) -> Optional[Dict]:
        if not token_hash:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT id, token_hash, name, user_agent, ip, created_at, last_seen_at "
                "FROM devices WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return _device_row(row) if row else None

    def touch_device(self, device_id: str, ip: str = "", now: Optional[int] = None) -> None:
        ts = int(time.time()) if now is None else int(now)
        clean_ip = (ip or "")[:64]
        with self._lock, self._connect() as db:
            if clean_ip:
                db.execute(
                    "UPDATE devices SET last_seen_at = ?, ip = ? WHERE id = ?",
                    (ts, clean_ip, str(device_id)),
                )
            else:
                db.execute(
                    "UPDATE devices SET last_seen_at = ? WHERE id = ?",
                    (ts, str(device_id)),
                )

    def list_devices(self) -> List[Dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, token_hash, name, user_agent, ip, created_at, last_seen_at "
                "FROM devices ORDER BY last_seen_at DESC, created_at DESC"
            ).fetchall()
        return [_device_row(r) for r in rows]

    def delete_device(self, device_id: str) -> bool:
        with self._lock, self._connect() as db:
            cur = db.execute("DELETE FROM devices WHERE id = ?", (str(device_id),))
            return cur.rowcount > 0

    def delete_devices_matching(self, user_agent: str, ip: str) -> int:
        ua = str(user_agent or "")
        if not ua:
            return 0
        with self._lock, self._connect() as db:
            cur = db.execute(
                "DELETE FROM devices WHERE user_agent = ? AND ip = ?",
                (ua, str(ip or "")),
            )
            return cur.rowcount

    def delete_other_devices(self, keep_device_id: str) -> int:
        with self._lock, self._connect() as db:
            cur = db.execute("DELETE FROM devices WHERE id != ?", (str(keep_device_id),))
            return cur.rowcount

    def delete_all_devices(self) -> int:
        with self._lock, self._connect() as db:
            cur = db.execute("DELETE FROM devices")
            return cur.rowcount



def _passkey_row(row) -> Dict:
    try:
        transports = json.loads(row[4]) if row[4] else []
    except (TypeError, ValueError):
        transports = []
    return {
        "id": str(row[0]),
        "credential_id": bytes(row[1]),
        "public_key": bytes(row[2]),
        "sign_count": int(row[3]),
        "transports": transports,
        "name": row[5] or "Passkey",
        "created_at": int(row[6]),
        "last_used_at": int(row[7]) if row[7] is not None else None,
    }


def _device_row(row) -> Dict:
    return {
        "id": str(row[0]),
        "token_hash": str(row[1]),
        "name": row[2] or "Browser",
        "user_agent": row[3] or "",
        "ip": row[4] or "",
        "created_at": int(row[5]),
        "last_seen_at": int(row[6]),
    }


def _history_id(row: Dict) -> str:
    if row.get("id") not in (None, ""):
        return "id:%s" % row["id"]
    if row.get("row_id") not in (None, ""):
        return "row:%s" % row["row_id"]
    return "d:%s:%s:%s" % (row.get("date") or 0, row.get("rating_key") or "",
                           row.get("user") or row.get("friendly_name") or "")


def _library_row(row) -> Dict:
    return {
        "ts": int(row[0]), "used": int(row[1]), "total": int(row[2]),
        "movies": int(row[3]), "tv": int(row[4]), "other": int(row[5]),
        "music": int(row[6]) if len(row) > 6 and row[6] is not None else 0,
        "downloads": int(row[7]) if len(row) > 7 and row[7] is not None else 0,
        "junk": int(row[8]) if len(row) > 8 and row[8] is not None else 0,
    }
