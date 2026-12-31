"""Read Tautulli and Plex SQLite databases without writing to them.

The files belong to other apps. Headroom opens them read-only, keeps the
connection brief, and falls back to the HTTP API if a file is missing,
locked, or does not look like the expected schema.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import match

log = logging.getLogger("headroom.localdb")

BUSY_MS = 200

TAUTULLI_CANDIDATES = (
    "~/.config/tautulli/tautulli.db",
    "~/.apps/tautulli/tautulli.db",
    "~/tautulli/tautulli.db",
    "~/.config/Tautulli/tautulli.db",
)

PLEX_CANDIDATES = (
    "~/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db",
    "~/.config/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db",
    "~/.apps/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db",
    "~/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db",
    "~/.config/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db",
)


class LocalDbError(RuntimeError):
    """The local database could not be read."""


def detect_tautulli(configured: str = "") -> Optional[str]:
    return _detect(configured, TAUTULLI_CANDIDATES)


def detect_plex(configured: str = "") -> Optional[str]:
    return _detect(configured, PLEX_CANDIDATES)


def _detect(configured: str, candidates: Sequence[str]) -> Optional[str]:
    if configured:
        path = os.path.expanduser(configured)
        if path and os.path.isfile(path) and os.access(path, os.R_OK):
            return path
        return None
    for candidate in candidates:
        path = os.path.expanduser(candidate)
        if path and os.path.isfile(path) and os.access(path, os.R_OK):
            return path
    return None


class _ReadOnlyConnection(sqlite3.Connection):
    """Connection subclass that can hold temp-copy metadata."""


def open_readonly(path: str) -> sqlite3.Connection:
    """Open a SQLite file read-only. Caller must close the connection."""
    if not path or not os.path.isfile(path):
        raise LocalDbError("database file is missing")
    try:
        return _connect_uri(path, immutable=False)
    except sqlite3.Error:
        pass
    copied = _copy_for_read(path)
    try:
        conn = _connect_uri(copied, immutable=False)
    except sqlite3.Error as exc:
        _cleanup_copy(copied)
        raise LocalDbError("could not open %s read-only: %s" % (path, exc)) from exc
    conn._headroom_copy = copied  # type: ignore[attr-defined]
    return conn


def close_readonly(conn: Optional[sqlite3.Connection]) -> None:
    if conn is None:
        return
    copied = getattr(conn, "_headroom_copy", None)
    try:
        conn.close()
    finally:
        if copied:
            _cleanup_copy(copied)


def _connect_uri(path: str, immutable: bool) -> sqlite3.Connection:
    quoted = urllib.parse.quote(os.path.abspath(path))
    query = "mode=ro"
    if immutable:
        query += "&immutable=1"
    conn = sqlite3.connect(
        "file:%s?%s" % (quoted, query),
        uri=True,
        timeout=max(BUSY_MS, 2500) / 1000.0,
        factory=_ReadOnlyConnection,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=%d" % max(BUSY_MS, 2500))
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.Error:
        try:
            conn.close()
        except Exception:
            pass
        raise


def _copy_for_read(path: str) -> str:
    folder = tempfile.mkdtemp(prefix="headroom-ro-")
    dest = os.path.join(folder, os.path.basename(path))
    try:
        shutil.copy2(path, dest)
        for suffix in ("-wal", "-shm"):
            side = path + suffix
            if os.path.isfile(side):
                shutil.copy2(side, dest + suffix)
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise LocalDbError("could not copy %s for read-only access: %s" % (path, exc)) from exc
    return dest


def _cleanup_copy(path: str) -> None:
    folder = os.path.dirname(path)
    try:
        shutil.rmtree(folder)
    except OSError:
        pass


def _columns(conn: sqlite3.Connection, table: str) -> List[str]:
    rows = conn.execute("PRAGMA table_info(%s)" % _ident(table)).fetchall()
    return [str(row[1]) for row in rows]


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _pick(columns: Iterable[str], *names: str) -> Optional[str]:
    have = set(columns)
    for name in names:
        if name in have:
            return name
    return None


def _ident(name: str) -> str:
    """Quote a SQLite identifier. Plex names a metadata_items column index."""
    return '"%s"' % str(name).replace('"', '""')


def tautulli_watched_thresholds(db_path: str) -> Tuple[int, int]:
    """Movie and TV watched percents from Tautulli's config.ini, else 85."""
    movie, tv = 85, 85
    folder = os.path.dirname(os.path.abspath(db_path or ""))
    candidates = [
        os.path.join(folder, "config.ini"),
        os.path.join(os.path.dirname(folder), "config.ini"),
    ]
    for candidate in candidates:
        if not os.path.isfile(candidate) or not os.access(candidate, os.R_OK):
            continue
        try:
            with open(candidate, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    text = line.strip()
                    if text.startswith("movie_watched_percent"):
                        movie = _percent_setting(text, movie)
                    elif text.startswith("tv_watched_percent"):
                        tv = _percent_setting(text, tv)
        except OSError:
            continue
        break
    return movie, tv


def _percent_setting(line: str, default: int) -> int:
    if "=" not in line:
        return default
    try:
        value = int(float(line.split("=", 1)[1].strip().strip('"')))
    except (TypeError, ValueError):
        return default
    return value if 1 <= value <= 100 else default


def read_tautulli_history(path: str, after_id: int = 0,
                          movie_watched: int = 85, tv_watched: int = 85) -> Tuple[List[Dict[str, Any]], int]:
    """Return history rows newer than after_id, and the highest id seen."""
    conn = open_readonly(path)
    try:
        if not _has_table(conn, "session_history"):
            raise LocalDbError("session_history table is missing")
        history_cols = _columns(conn, "session_history")
        id_col = _pick(history_cols, "id", "row_id")
        if not id_col:
            raise LocalDbError("session_history has no id column")
        meta_cols = _columns(conn, "session_history_metadata") if _has_table(conn, "session_history_metadata") else []
        user_cols = _columns(conn, "users") if _has_table(conn, "users") else []
        select = ["h.%s AS hist_id" % _ident(id_col)]
        for alias, names in (
            ("reference_id", ("reference_id",)),
            ("rating_key", ("rating_key",)),
            ("parent_rating_key", ("parent_rating_key",)),
            ("grandparent_rating_key", ("grandparent_rating_key",)),
            ("media_type", ("media_type",)),
            ("user", ("user", "username")),
            ("user_id", ("user_id",)),
            ("friendly_name", ("friendly_name",)),
            ("started", ("started", "date", "stopped")),
            ("stopped", ("stopped", "started", "date")),
            ("watched_status", ("watched_status",)),
            ("percent_complete", ("percent_complete",)),
            ("view_offset", ("view_offset", "viewOffset")),
            ("play_duration", ("play_duration", "playDuration")),
            ("paused_counter", ("paused_counter", "pausedCounter")),
        ):
            col = _pick(history_cols, *names)
            if col:
                select.append("h.%s AS %s" % (_ident(col), alias))
        join = ""
        duration_bits = []
        if "duration" in history_cols:
            duration_bits.append("h.%s" % _ident("duration"))
        if meta_cols:
            meta_id = _pick(meta_cols, "id", "row_id")
            if meta_id:
                join = " LEFT JOIN session_history_metadata m ON m.%s = h.%s" % (_ident(meta_id), _ident(id_col))
                for alias, names in (
                    ("title", ("title",)),
                    ("year", ("year",)),
                    ("grandparent_title", ("grandparent_title",)),
                    ("parent_media_index", ("parent_media_index",)),
                    ("media_index", ("media_index",)),
                    ("guid", ("guid",)),
                    ("grandparent_guid", ("grandparent_guid",)),
                ):
                    col = _pick(meta_cols, *names)
                    if col:
                        select.append("m.%s AS %s" % (_ident(col), alias))
                if "duration" in meta_cols:
                    duration_bits.insert(0, "m.%s" % _ident("duration"))
        if _has_table(conn, "session_history_media_info"):
            info_cols = _columns(conn, "session_history_media_info")
            info_id = _pick(info_cols, "id", "row_id")
            if info_id and "duration" in info_cols:
                join += " LEFT JOIN session_history_media_info i ON i.%s = h.%s" % (_ident(info_id), _ident(id_col))
                duration_bits.append("i.%s" % _ident("duration"))
        if len(duration_bits) == 1:
            select.append("%s AS duration" % duration_bits[0])
        elif duration_bits:
            select.append("COALESCE(%s) AS duration" % ", ".join(duration_bits))
        if user_cols and _pick(history_cols, "user_id") and _pick(user_cols, "user_id"):
            join += " LEFT JOIN users u ON u.user_id = h.user_id"
            if _pick(user_cols, "friendly_name"):
                select.append("u.friendly_name AS user_friendly")
            if _pick(user_cols, "username"):
                select.append("u.username AS user_name")
        sql = "SELECT %s FROM session_history h%s WHERE h.%s > ? ORDER BY h.%s" % (
            ", ".join(select), join, _ident(id_col), _ident(id_col))
        rows = []
        highest = int(after_id or 0)
        for raw in conn.execute(sql, (int(after_id or 0),)):
            item = dict(raw)
            hist_id = int(item.get("hist_id") or 0)
            highest = max(highest, hist_id)
            stamp = item.get("stopped") or item.get("started") or 0
            name = item.get("friendly_name") or item.get("user_friendly") or item.get("user") or item.get("user_name") or ""
            rows.append({
                "id": hist_id,
                "reference_id": item.get("reference_id") or hist_id,
                "date": stamp,
                "rating_key": item.get("rating_key"),
                "parent_rating_key": item.get("parent_rating_key"),
                "grandparent_rating_key": item.get("grandparent_rating_key"),
                "media_type": item.get("media_type"),
                "user": item.get("user") or item.get("user_name") or name,
                "friendly_name": name,
                "title": item.get("title"),
                "year": item.get("year"),
                "grandparent_title": item.get("grandparent_title"),
                "parent_media_index": item.get("parent_media_index"),
                "media_index": item.get("media_index"),
                "guid": item.get("guid") or "",
                "grandparent_guid": item.get("grandparent_guid") or "",
                "watched_status": item.get("watched_status"),
                "percent_complete": item.get("percent_complete"),
                "view_offset": item.get("view_offset"),
                "duration": item.get("duration"),
                "play_duration": item.get("play_duration"),
                "paused_counter": item.get("paused_counter"),
            })
        return _group_history(rows, movie_watched, tv_watched), highest
    except sqlite3.Error as exc:
        raise LocalDbError("tautulli history read failed: %s" % exc) from exc
    finally:
        close_readonly(conn)


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _group_history(rows: List[Dict[str, Any]], movie_watched: int, tv_watched: int) -> List[Dict[str, Any]]:
    """One viewing can be several session rows. Keep the furthest offset."""
    grouped = {}  # type: Dict[str, Dict[str, Any]]
    order = []
    for row in rows:
        key = str(row.get("reference_id") or row.get("id") or "")
        current = grouped.get(key)
        if current is None:
            grouped[key] = dict(row)
            order.append(key)
            continue
        prev_id = current.get("id")
        prev_date = _safe_int(current.get("date"))
        prev_duration = current.get("duration")
        prev_watched = current.get("watched_status")
        if _safe_int(row.get("view_offset")) >= _safe_int(current.get("view_offset")):
            grouped[key] = dict(row)
            grouped[key]["id"] = prev_id
        if prev_date > _safe_int(grouped[key].get("date")):
            grouped[key]["date"] = prev_date
        if not grouped[key].get("duration") and (prev_duration or row.get("duration")):
            grouped[key]["duration"] = prev_duration or row.get("duration")
        if grouped[key].get("watched_status") in (None, "") and prev_watched not in (None, ""):
            grouped[key]["watched_status"] = prev_watched
    out = []
    for key in order:
        row = grouped[key]
        row["id"] = row.get("reference_id") or row.get("id")
        _fill_progress(row, movie_watched, tv_watched)
        out.append(row)
    return out


def _fill_progress(row: Dict[str, Any], movie_watched: int, tv_watched: int) -> None:
    percent = row.get("percent_complete")
    if percent in (None, ""):
        try:
            offset = float(row.get("view_offset") or 0)
            duration = float(row.get("duration") or 0)
        except (TypeError, ValueError):
            offset, duration = 0.0, 0.0
        if duration > 0:
            percent = int(round(offset / duration * 100.0))
            row["percent_complete"] = max(0, min(100, percent))
        else:
            row["percent_complete"] = None
            percent = None
    if row.get("watched_status") in (None, "") and percent not in (None, ""):
        threshold = tv_watched if row.get("media_type") == "episode" else movie_watched
        try:
            value = float(percent)
        except (TypeError, ValueError):
            return
        if value >= threshold:
            row["watched_status"] = 1
        elif value >= 50:
            row["watched_status"] = 0.5
        else:
            row["watched_status"] = 0


def read_tautulli_users(path: str) -> List[Dict[str, Any]]:
    conn = open_readonly(path)
    try:
        if not _has_table(conn, "users"):
            raise LocalDbError("users table is missing")
        cols = _columns(conn, "users")
        fields = []
        for alias, names in (
            ("user_id", ("user_id", "id")),
            ("username", ("username", "user")),
            ("friendly_name", ("friendly_name", "username")),
            ("last_seen", ("last_seen",)),
        ):
            col = _pick(cols, *names)
            if col:
                fields.append("%s AS %s" % (_ident(col), alias))
        if not fields:
            raise LocalDbError("users table has no usable columns")
        rows = []
        for raw in conn.execute("SELECT %s FROM users" % ", ".join(fields)):
            item = dict(raw)
            rows.append({
                "user_id": item.get("user_id"),
                "username": item.get("username") or "",
                "friendly_name": item.get("friendly_name") or item.get("username") or "",
                "last_seen": item.get("last_seen"),
            })
        return rows
    except sqlite3.Error as exc:
        raise LocalDbError("tautulli users read failed: %s" % exc) from exc
    finally:
        close_readonly(conn)


def read_plex_items(path: str) -> Dict[str, Dict[str, Any]]:
    """Map rating key to paths, size, added_at and external ids."""
    reset_file_cache()
    conn = open_readonly(path)
    try:
        if not _has_table(conn, "metadata_items"):
            raise LocalDbError("metadata_items table is missing")
        cols = _columns(conn, "metadata_items")
        id_col = _pick(cols, "id")
        if not id_col:
            raise LocalDbError("metadata_items has no id")
        type_col = _pick(cols, "metadata_type", "metadataType")
        title_col = _pick(cols, "title")
        year_col = _pick(cols, "year")
        added_col = _pick(cols, "added_at", "addedAt")
        guid_col = _pick(cols, "guid")
        parent_col = _pick(cols, "parent_id", "parentId")
        section_col = _pick(cols, "library_section_id", "librarySectionID", "librarySectionId")
        index_col = _pick(cols, "index", "media_index", "mediaIndex")
        duration_col = _pick(cols, "duration")
        deleted_col = _pick(cols, "deleted_at", "deletedAt")
        select = ["%s AS id" % _ident(id_col)]
        if type_col:
            select.append("%s AS metadata_type" % _ident(type_col))
        if title_col:
            select.append("%s AS title" % _ident(title_col))
        if year_col:
            select.append("%s AS year" % _ident(year_col))
        if added_col:
            select.append("%s AS added_at" % _ident(added_col))
        if guid_col:
            select.append("%s AS guid" % _ident(guid_col))
        if parent_col:
            select.append("%s AS parent_id" % _ident(parent_col))
        if section_col:
            select.append("%s AS library_section_id" % _ident(section_col))
        if index_col:
            select.append("%s AS item_index" % _ident(index_col))
        if duration_col:
            select.append("%s AS duration" % _ident(duration_col))
        if deleted_col:
            select.append("%s AS deleted_at" % _ident(deleted_col))
        items = {}
        for raw in conn.execute("SELECT %s FROM metadata_items" % ", ".join(select)):
            item = dict(raw)
            key = str(item.get("id"))
            items[key] = {
                "rating_key": key,
                "title": item.get("title") or "",
                "year": item.get("year"),
                "added_at": item.get("added_at"),
                "guid": item.get("guid") or "",
                "metadata_type": item.get("metadata_type"),
                "parent_id": item.get("parent_id"),
                "library_section_id": item.get("library_section_id"),
                "index": item.get("item_index"),
                "duration": item.get("duration"),
                "deleted_at": item.get("deleted_at"),
                "files": [],
                "size": 0,
                "guids": [],
            }
        dir_cache: Dict[str, Optional[set]] = {}
        _attach_files(conn, items, dir_cache)
        _attach_guids(conn, items)
        _attach_watch(conn, items)
        _roll_show_files(items)
        _roll_watch(items)
        return items
    except sqlite3.Error as exc:
        raise LocalDbError("plex library read failed: %s" % exc) from exc
    finally:
        close_readonly(conn)


def _attach_files(conn: sqlite3.Connection, items: Dict[str, Dict[str, Any]],
                  dir_cache: Optional[Dict[str, Optional[set]]] = None) -> None:
    if not (_has_table(conn, "media_items") and _has_table(conn, "media_parts")):
        return
    media_cols = _columns(conn, "media_items")
    part_cols = _columns(conn, "media_parts")
    media_id = _pick(media_cols, "id")
    meta_id = _pick(media_cols, "metadata_item_id", "metadataItemId")
    part_media = _pick(part_cols, "media_item_id", "mediaItemId")
    file_col = _pick(part_cols, "file")
    size_col = _pick(part_cols, "size")
    media_deleted = _pick(media_cols, "deleted_at", "deletedAt")
    part_deleted = _pick(part_cols, "deleted_at", "deletedAt")
    width_col = _pick(media_cols, "width")
    height_col = _pick(media_cols, "height")
    if not (media_id and meta_id and part_media and file_col):
        return
    size_sql = (", p.%s AS size" % _ident(size_col)) if size_col else ", 0 AS size"
    width_sql = (", m.%s AS width" % _ident(width_col)) if width_col else ", NULL AS width"
    height_sql = (", m.%s AS height" % _ident(height_col)) if height_col else ", NULL AS height"
    media_deleted_sql = (", m.%s AS media_deleted" % _ident(media_deleted)) if media_deleted else ", NULL AS media_deleted"
    part_deleted_sql = (", p.%s AS part_deleted" % _ident(part_deleted)) if part_deleted else ", NULL AS part_deleted"
    sql = (
        "SELECT m.%s AS rating_key, p.%s AS file%s%s%s%s%s "
        "FROM media_items m JOIN media_parts p ON p.%s = m.%s"
        % (_ident(meta_id), _ident(file_col), size_sql, media_deleted_sql, part_deleted_sql,
           width_sql, height_sql, _ident(part_media), _ident(media_id))
    )
    has_live_part = set()
    has_deleted_part = set()
    for raw in conn.execute(sql):
        rk = str(raw["rating_key"])
        item = items.get(rk)
        if not item:
            continue
        path = str(raw["file"] or "")
        # Plex can leave a stale metadata_items.deleted_at after replacing a
        # file, or mark one media_item/media_part deleted while another live
        # copy is still attached and on disk.
        part_deleted = (_plex_deleted(raw["media_deleted"])
                        or _plex_deleted(raw["part_deleted"]))
        if path and not file_present(path, dir_cache):
            continue
        if (part_deleted or _plex_deleted(item.get("deleted_at"))) and not path:
            continue
        if part_deleted:
            has_deleted_part.add(rk)
        else:
            has_live_part.add(rk)
        # The same file can be attached through more than one media row.
        # Count that path once so a season is not larger than its files.
        if path and path in item["files"]:
            continue
        if path:
            item["files"].append(path)
        if raw["width"] and not item.get("width"):
            item["width"] = raw["width"]
        if raw["height"] and not item.get("height"):
            item["height"] = raw["height"]
        disk = disk_file_bytes(path)
        if disk is not None:
            item["size"] += disk
        else:
            try:
                item["size"] += int(raw["size"] or 0)
            except (TypeError, ValueError):
                pass
    for rk, item in items.items():
        if rk in has_live_part:
            item["plex_deleted"] = False
        elif rk in has_deleted_part:
            item["plex_deleted"] = True
        else:
            item["plex_deleted"] = False
    _keep_files_on_disk(items)


def _plex_deleted(value: Any) -> bool:
    if value in (None, "", 0, "0"):
        return False
    return True


_FILE_CACHE = {}  # type: Dict[str, Optional[set]]
_FILE_LOCK = threading.Lock()


def reset_file_cache() -> None:
    with _FILE_LOCK:
        _FILE_CACHE.clear()


def file_present(path: str, cache: Optional[Dict[str, Optional[set]]] = None) -> bool:
    """False when the folder is here and the file is gone.

    A path whose folder is not on this machine may be a mapped library path,
    so that file is kept. Each folder is listed once per rebuild.
    """
    if not path or not os.path.isabs(path):
        return True
    folder = os.path.dirname(path)
    if not folder:
        return True
    if cache is not None:
        if folder not in cache:
            try:
                cache[folder] = set(os.listdir(folder))
            except OSError:
                cache[folder] = None
        names = cache[folder]
    else:
        with _FILE_LOCK:
            names = _FILE_CACHE.get(folder, ...)
        if names is ...:
            try:
                listing = set(os.listdir(folder))
            except OSError:
                listing = None
            with _FILE_LOCK:
                _FILE_CACHE[folder] = listing
            names = listing
    if names is None:
        return True
    return os.path.basename(path) in names


def _plex_file_present(path: str) -> bool:
    return file_present(path)


def disk_file_bytes(path: str) -> Optional[int]:
    """Size of a file that is on disk now. None when this machine cannot see it."""
    if not path or not os.path.isabs(path):
        return None
    try:
        if os.path.isfile(path):
            return int(os.path.getsize(path))
    except OSError:
        return 0
    folder = os.path.dirname(path)
    if folder and os.path.isdir(folder):
        return 0
    return None


def existing_bytes(paths) -> Optional[int]:
    """Sum files that exist on disk. None when none of the paths can be checked."""
    files = [str(path) for path in (paths or []) if path]
    if not files:
        return None
    visible = False
    total = 0
    for path in files:
        size = disk_file_bytes(path)
        if size is None:
            continue
        visible = True
        total += size
    if not visible:
        return None
    return total


def present_files(paths) -> List[str]:
    """Keep files that exist. If the disk is visible, drop the ones that do not."""
    files = [str(path) for path in (paths or []) if path]
    if existing_bytes(files) is None:
        return files
    kept = []
    for path in files:
        size = disk_file_bytes(path)
        if size:
            kept.append(path)
    return kept


def _keep_files_on_disk(items: Dict[str, Dict[str, Any]]) -> None:
    """Drop old Plex versions whose files are gone, and size from disk."""
    for item in items.values():
        files = list(item.get("files") or [])
        if not files:
            continue
        visible = False
        total = 0
        kept = []
        for path in files:
            size = disk_file_bytes(str(path))
            if size is None:
                continue
            visible = True
            total += size
            if size > 0:
                kept.append(str(path))
        if not visible:
            continue
        item["files"] = kept
        item["size"] = total


def _remember_guid(item: Dict[str, Any], value: Any) -> None:
    text = str(value or "").strip()
    if not text:
        return
    item["guids"].append(text)
    item["guids"].extend(_guid_tokens(text))


def _attach_guids(conn: sqlite3.Connection, items: Dict[str, Dict[str, Any]]) -> None:
    for item in items.values():
        _remember_guid(item, item.get("guid") or "")
    if _has_table(conn, "taggings") and _has_table(conn, "tags"):
        tag_cols = _columns(conn, "tags")
        tagging_cols = _columns(conn, "taggings")
        tag_id = _pick(tag_cols, "id")
        tag_text = _pick(tag_cols, "tag")
        tagging_tag = _pick(tagging_cols, "tag_id", "tagId")
        tagging_meta = _pick(tagging_cols, "metadata_item_id", "metadataItemId")
        if tag_id and tag_text and tagging_tag and tagging_meta:
            sql = (
                "SELECT g.%s AS rating_key, t.%s AS tag FROM taggings g "
                "JOIN tags t ON t.%s = g.%s" % (
                    _ident(tagging_meta), _ident(tag_text), _ident(tag_id), _ident(tagging_tag))
            )
            tag_type = _pick(tag_cols, "tag_type", "tagType")
            if tag_type:
                # 314 is Plex's external-id tag. Other tags are genres and labels.
                sql += " WHERE t.%s = 314" % _ident(tag_type)
            for raw in conn.execute(sql):
                item = items.get(str(raw["rating_key"]))
                if item:
                    _remember_guid(item, raw["tag"])
    for table in ("guids", "metadata_item_guids"):
        if not _has_table(conn, table):
            continue
        cols = _columns(conn, table)
        meta = _pick(cols, "metadata_item_id", "metadataItemId", "id")
        guid = _pick(cols, "guid", "tag", "external_id")
        if not (meta and guid):
            continue
        for raw in conn.execute(
            "SELECT %s AS rating_key, %s AS guid FROM %s" % (_ident(meta), _ident(guid), _ident(table))
        ):
            item = items.get(str(raw["rating_key"]))
            if item:
                _remember_guid(item, raw["guid"])
    for item in items.values():
        seen = set()
        unique = []
        for guid in item["guids"]:
            if guid not in seen:
                seen.add(guid)
                unique.append(guid)
        item["guids"] = unique


def _as_int(value: Any) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _account_names(conn: sqlite3.Connection) -> Dict[str, str]:
    if not _has_table(conn, "accounts"):
        return {}
    cols = _columns(conn, "accounts")
    id_col = _pick(cols, "id")
    name_col = _pick(cols, "name", "title")
    if not id_col or not name_col:
        return {}
    names = {}
    for raw in conn.execute("SELECT %s AS id, %s AS name FROM accounts" % (_ident(id_col), _ident(name_col))):
        if raw["id"] in (None, "") or not raw["name"]:
            continue
        names[str(raw["id"])] = str(raw["name"])
    return names


def _empty_watch() -> Dict[str, Any]:
    return {"view_count": 0, "view_rows": 0, "last_viewed_at": None, "partial": False}


def _watch_from(view_count: int, view_rows: int, last_viewed_at: Optional[int]) -> Dict[str, Any]:
    views = int(view_count or 0) + int(view_rows or 0)
    seen = int(last_viewed_at) if last_viewed_at else None
    return {
        "view_count": int(view_count or 0),
        "view_rows": int(view_rows or 0),
        "last_viewed_at": seen,
        "partial": bool(seen and views <= 0),
    }


def _attach_watch(conn: sqlite3.Connection, items: Dict[str, Dict[str, Any]]) -> None:
    """Plex's own play counts. view_count or a views row is watched; a timestamp alone is partly."""
    by_guid = {}

    def index_guid(guid, key):
        text = str(guid or "").strip()
        if not text:
            return
        by_guid.setdefault(text.lower(), []).append(key)
        for token in match.guid_tokens(text):
            by_guid.setdefault(token.lower(), []).append(key)

    def keys_for_guid(guid):
        text = str(guid or "").strip()
        found = []
        if text:
            found.extend(by_guid.get(text.lower(), []))
        for token in match.guid_tokens(text):
            found.extend(by_guid.get(token.lower(), []))
        return found

    for item in items.values():
        item["watch"] = _empty_watch()
        index_guid(item.get("guid"), item["rating_key"])
        for guid in item.get("guids") or []:
            index_guid(guid, item["rating_key"])
    counts = {}  # type: Dict[str, Dict[str, Any]]

    def bucket(key: str) -> Dict[str, Any]:
        row = counts.setdefault(key, {"view_count": 0, "view_rows": 0, "last_viewed_at": None})
        return row

    def remember(key: str, view_count: int = 0, view_rows: int = 0, seen: Optional[int] = None) -> None:
        row = bucket(str(key))
        row["view_count"] += int(view_count or 0)
        row["view_rows"] += int(view_rows or 0)
        if seen and (row["last_viewed_at"] is None or int(seen) > int(row["last_viewed_at"])):
            row["last_viewed_at"] = int(seen)

    if _has_table(conn, "metadata_item_settings"):
        cols = _columns(conn, "metadata_item_settings")
        count_col = _pick(cols, "view_count", "viewCount")
        seen_col = _pick(cols, "last_viewed_at", "lastViewedAt")
        guid_col = _pick(cols, "guid")
        meta_col = _pick(cols, "metadata_item_id", "metadataItemId")
        account_col = _pick(cols, "account_id", "accountId")
        account_names = _account_names(conn)
        if count_col or seen_col:
            selected = []
            if guid_col:
                selected.append("%s AS guid" % _ident(guid_col))
            else:
                selected.append("'' AS guid")
            if meta_col:
                selected.append("%s AS metadata_item_id" % _ident(meta_col))
            else:
                selected.append("NULL AS metadata_item_id")
            if account_col:
                selected.append("%s AS account_id" % _ident(account_col))
            else:
                selected.append("NULL AS account_id")
            selected.append("%s AS view_count" % (_ident(count_col) if count_col else "0"))
            selected.append("%s AS last_viewed_at" % (_ident(seen_col) if seen_col else "NULL"))
            for raw in conn.execute("SELECT %s FROM metadata_item_settings" % ", ".join(selected)):
                keys = []
                if raw["metadata_item_id"] not in (None, ""):
                    keys.append(str(raw["metadata_item_id"]))
                keys.extend(keys_for_guid(raw["guid"]))
                seen_keys = set()
                account = account_names.get(str(raw["account_id"])) if raw["account_id"] not in (None, "") else ""
                for key in keys:
                    if key in items and key not in seen_keys:
                        seen_keys.add(key)
                        remember(key, raw["view_count"] or 0, 0, _as_int(raw["last_viewed_at"]))
                        if account and (raw["view_count"] or raw["last_viewed_at"]):
                            bucket(key).setdefault("accounts", []).append({
                                "name": account,
                                "view_count": int(raw["view_count"] or 0),
                                "last_viewed_at": _as_int(raw["last_viewed_at"]),
                            })
    if _has_table(conn, "metadata_item_views"):
        cols = _columns(conn, "metadata_item_views")
        guid_col = _pick(cols, "guid")
        meta_col = _pick(cols, "metadata_item_id", "metadataItemId")
        seen_col = _pick(cols, "viewed_at", "viewedAt", "created_at")
        if guid_col or meta_col:
            selected = []
            selected.append("%s AS guid" % (_ident(guid_col) if guid_col else "''"))
            selected.append("%s AS metadata_item_id" % (_ident(meta_col) if meta_col else "NULL"))
            selected.append("%s AS viewed_at" % (_ident(seen_col) if seen_col else "NULL"))
            for raw in conn.execute("SELECT %s FROM metadata_item_views" % ", ".join(selected)):
                keys = []
                if raw["metadata_item_id"] not in (None, ""):
                    keys.append(str(raw["metadata_item_id"]))
                keys.extend(keys_for_guid(raw["guid"]))
                seen_keys = set()
                for key in keys:
                    if key in items and key not in seen_keys:
                        seen_keys.add(key)
                        remember(key, 0, 1, _as_int(raw["viewed_at"]))
    for key, row in counts.items():
        if key in items:
            watch = _watch_from(row["view_count"], row["view_rows"], row["last_viewed_at"])
            if row.get("accounts"):
                watch["accounts"] = row["accounts"]
            items[key]["watch"] = watch


def _roll_watch(items: Dict[str, Dict[str, Any]]) -> None:
    """Episode plays count for the season and the show."""
    by_parent = {}  # type: Dict[str, List[Dict[str, Any]]]
    for item in items.values():
        parent = item.get("parent_id")
        if parent not in (None, "", 0, "0"):
            by_parent.setdefault(str(parent), []).append(item)
    for item in items.values():
        if item.get("metadata_type") not in (2, "2", "show"):
            continue
        own = item.get("watch") or _empty_watch()
        view_count = _safe_int(own.get("view_count"))
        view_rows = _safe_int(own.get("view_rows"))
        last = own.get("last_viewed_at")
        accounts_by_name = {}  # type: Dict[str, Dict[str, Any]]

        def _merge_accounts(acct_list) -> None:
            if isinstance(acct_list, dict):
                acct_iter = [{"name": k, **v} for k, v in acct_list.items() if isinstance(v, dict)]
            elif isinstance(acct_list, list):
                acct_iter = [a for a in acct_list if isinstance(a, dict)]
            else:
                return
            for acct in acct_iter:
                acct_name = str(acct.get("name") or "")
                if not acct_name:
                    continue
                prev = accounts_by_name.get(acct_name) or {}
                prev_last = _safe_int(prev.get("last_viewed_at"))
                cur_last = _safe_int(acct.get("last_viewed_at"))
                merged_last = max(prev_last, cur_last) or None
                accounts_by_name[acct_name] = {
                    "name": acct_name,
                    "view_count": _safe_int(prev.get("view_count")) + _safe_int(acct.get("view_count")),
                    "view_rows": _safe_int(prev.get("view_rows")) + _safe_int(acct.get("view_rows")),
                    "last_viewed_at": merged_last,
                }

        _merge_accounts(own.get("accounts"))
        seasons = {}
        rolled_count = 0
        rolled_rows = 0
        rolled_last = None
        for season in by_parent.get(str(item.get("rating_key") or item.get("id") or ""), []):
            s_watch = season.get("watch") or {}
            season_count = _safe_int(s_watch.get("view_count"))
            season_rows = _safe_int(s_watch.get("view_rows"))
            season_last = s_watch.get("last_viewed_at")
            _merge_accounts(s_watch.get("accounts"))
            number = season.get("index")
            for episode in by_parent.get(str(season.get("rating_key") or season.get("id") or ""), []):
                e_watch = episode.get("watch") or {}
                season_count += _safe_int(e_watch.get("view_count"))
                season_rows += _safe_int(e_watch.get("view_rows"))
                seen = e_watch.get("last_viewed_at")
                if seen and (season_last is None or _safe_int(seen) > _safe_int(season_last)):
                    season_last = _safe_int(seen)
                _merge_accounts(e_watch.get("accounts"))
            if number not in (None, "", 0, "0"):
                try:
                    seasons[str(int(number))] = _watch_from(season_count, season_rows, season_last)
                except (TypeError, ValueError):
                    pass
            rolled_count += season_count
            rolled_rows += season_rows
            if season_last and (rolled_last is None or _safe_int(season_last) > _safe_int(rolled_last)):
                rolled_last = _safe_int(season_last)
        if rolled_count > view_count:
            view_count = rolled_count
        if rolled_rows > view_rows:
            view_rows = rolled_rows
        if rolled_last and (last is None or _safe_int(rolled_last) > _safe_int(last)):
            last = _safe_int(rolled_last)
        merged_watch = _watch_from(view_count, view_rows, last)
        if accounts_by_name:
            merged_watch["accounts"] = list(accounts_by_name.values())
        item["watch"] = merged_watch
        item["season_watch"] = seasons


def _roll_show_files(items: Dict[str, Dict[str, Any]]) -> None:
    """Copy episode paths up to the parent show so a show row can match by path."""
    by_parent = {}  # type: Dict[str, List[Dict[str, Any]]]
    for item in items.values():
        parent = item.get("parent_id")
        if parent in (None, "", 0, "0"):
            continue
        by_parent.setdefault(str(parent), []).append(item)
    for item in items.values():
        if item.get("metadata_type") not in (2, "2", "show"):
            continue
        stack = list(by_parent.get(item["rating_key"], []))
        seen = set()
        seen_files = set(item.get("files") or [])
        ep_duration = 0
        while stack:
            child = stack.pop()
            if child["rating_key"] in seen:
                continue
            seen.add(child["rating_key"])
            child_files = child.get("files") or []
            added_new = False
            for fpath in child_files:
                if fpath not in seen_files:
                    seen_files.add(fpath)
                    item["files"].append(fpath)
                    added_new = True
            if added_new or not child_files:
                item["size"] += _safe_int(child.get("size"))
            if child.get("metadata_type") in (4, "4", "episode"):
                child_duration = item_duration(child.get("duration"))
                if child_duration:
                    ep_duration += child_duration
            child_added = _as_int(child.get("added_at"))
            if child_added and (not item.get("file_added") or child_added < _safe_int(item["file_added"])):
                item["file_added"] = child_added
            stack.extend(by_parent.get(child["rating_key"], []))
        if ep_duration > 0:
            item["duration"] = ep_duration


def item_duration(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _guid_tokens(value: str) -> List[str]:
    return match.guid_tokens(value)


def read_plex_sections(path: str) -> List[Dict[str, Any]]:
    """Library sections and their root folders, when the Plex schema has them."""
    conn = open_readonly(path)
    try:
        if not (_has_table(conn, "library_sections") and _has_table(conn, "section_locations")):
            return []
        section_cols = _columns(conn, "library_sections")
        location_cols = _columns(conn, "section_locations")
        section_id = _pick(section_cols, "id")
        name_col = _pick(section_cols, "name")
        type_col = _pick(section_cols, "section_type", "sectionType")
        loc_section = _pick(location_cols, "library_section_id", "librarySectionID")
        root_col = _pick(location_cols, "root_path", "rootPath")
        if not (section_id and loc_section and root_col):
            return []
        sections = {}
        select = ["%s AS id" % _ident(section_id)]
        if name_col:
            select.append("%s AS name" % _ident(name_col))
        if type_col:
            select.append("%s AS section_type" % _ident(type_col))
        for raw in conn.execute("SELECT %s FROM library_sections" % ", ".join(select)):
            item = dict(raw)
            key = str(item.get("id"))
            sections[key] = {
                "id": key,
                "name": item.get("name") or "",
                "section_type": item.get("section_type"),
                "roots": [],
            }
        for raw in conn.execute(
            "SELECT %s AS section_id, %s AS root_path FROM section_locations" % (
                _ident(loc_section), _ident(root_col))
        ):
            section = sections.get(str(raw["section_id"]))
            if section is not None and raw["root_path"]:
                section["roots"].append(str(raw["root_path"]))
        return list(sections.values())
    except sqlite3.Error as exc:
        raise LocalDbError("plex section read failed: %s" % exc) from exc
    finally:
        close_readonly(conn)


def enrich_media_row(row: Dict[str, Any], plex_items: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Copy Plex path, size, added date and guids onto a media row."""
    item = plex_items.get(str(row.get("rating_key") or ""))
    if not item:
        return row
    out = dict(row)
    if item.get("files") and not out.get("file"):
        out["file"] = item["files"][0]
        out["files"] = list(item["files"])
    if item.get("size") and not out.get("file_size"):
        out["file_size"] = item["size"]
    if item.get("added_at") and not out.get("added_at"):
        out["added_at"] = item["added_at"]
    if item.get("file_added") and not out.get("file_added"):
        out["file_added"] = item["file_added"]
    if item.get("guids"):
        out["guids"] = list(item["guids"])
    if item.get("duration") and not out.get("duration"):
        out["duration"] = item.get("duration")
    return out
