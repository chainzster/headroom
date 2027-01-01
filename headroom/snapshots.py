"""Hourly Movies / TV / Other snapshots and the usage-chart series.

Hourly rows stay for 30 days. After that, each UTC day is replaced by that
day's last hourly snapshot and kept indefinitely. Only real recorded
snapshots are returned to the chart.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import categories
from .config import Config
from .quota import QuotaError, read_usage
from .radarr import Radarr
from .servarr import ServiceError
from .sonarr import Sonarr
from .storage import Store

log = logging.getLogger("headroom.snapshots")

HOUR = 3600
DAY = 86400
HOURLY_KEEP_DAYS = 30
RANGES = {"24h": DAY, "7d": 7 * DAY, "30d": 30 * DAY, "90d": 90 * DAY, "1y": 365 * DAY}
SHORT_RANGES = ("24h", "7d", "30d")

_LOCK = threading.Lock()


def movie_bytes(movies: List[Dict]) -> int:
    return sum(int(movie.get("sizeOnDisk") or 0) for movie in movies)


def tv_bytes(series: List[Dict]) -> int:
    total = 0
    for show in series:
        stats = show.get("statistics") or {}
        if stats.get("sizeOnDisk") is not None:
            total += int(stats.get("sizeOnDisk") or 0)
            continue
        for season in show.get("seasons") or []:
            total += int((season.get("statistics") or {}).get("sizeOnDisk") or 0)
    return total


def split_other(used: int, movies: int, tv: int) -> int:
    return max(int(used) - int(movies) - int(tv), 0)


def hour_start(ts: int) -> int:
    return int(ts) - (int(ts) % HOUR)


def day_start(ts: int) -> int:
    return int(ts) - (int(ts) % DAY)


def grain_for(rng: str) -> str:
    return "hourly" if rng in SHORT_RANGES else "daily"


def maybe_capture(cfg: Config, store: Store, now: Optional[int] = None) -> Optional[Dict]:
    """Record a snapshot when the last one is missing or at least an hour old."""
    if store is None:
        return None
    stamp = int(now if now is not None else time.time())
    latest = store.latest_library_hourly()
    if latest and stamp - int(latest["ts"]) < HOUR and hour_start(latest["ts"]) == hour_start(stamp):
        rollup(store, stamp)
        return latest
    return capture(cfg, store, stamp)


def capture(cfg: Config, store: Store, now: Optional[int] = None,
            movies: Optional[List[Dict]] = None, series: Optional[List[Dict]] = None) -> Dict:
    """Read quota and store one hourly row using consistent on-disk category totals."""
    stamp = int(now if now is not None else time.time())
    latest = store.latest_library_hourly()
    if latest and hour_start(latest["ts"]) == hour_start(stamp):
        rollup(store, stamp)
        return latest
    # Perform network/subprocess calls outside _LOCK.
    used, total = _quota_pair(cfg, store)
    if total <= 0:
        log.warning("Skipping hourly snapshot because quota total is unknown")
        return latest or {}
    if (movies is None or series is None) and not _has_store_category_split(store):
        movies, series = _library_lists(cfg, store, stamp)
    with _LOCK:
        latest = store.latest_library_hourly()
        if latest and hour_start(latest["ts"]) == hour_start(stamp):
            rollup(store, stamp)
            return latest
        split = _split_from_store(store, movies, series, used)
        store.add_library_hourly(
            stamp, used, total, split["movies"], split["tv"], split["other"], split["music"],
            split["downloads"], split["junk"])
        rollup(store, stamp)
        return {
            "ts": stamp, "used": used, "total": total,
            "movies": split["movies"], "tv": split["tv"],
            "music": split["music"], "other": split["other"],
            "downloads": split["downloads"], "junk": split["junk"],
        }


def rollup(store: Store, now: Optional[int] = None) -> int:
    """Turn hourly rows into daily last-value rows once their UTC day is older than 30 days."""
    stamp = int(now if now is not None else time.time())
    cutoff_day = day_start(stamp - HOURLY_KEEP_DAYS * DAY)
    rolled = 0
    for day in store.library_hourly_days_before(cutoff_day):
        if store.rollup_library_day(day):
            rolled += 1
    return rolled


def chart_payload(cfg: Config, store: Store, rng: str,
                  now: Optional[int] = None) -> Dict[str, Any]:
    if rng not in RANGES:
        rng = "90d"
    stamp = int(now if now is not None else time.time())
    grain = grain_for(rng)
    since = stamp - RANGES[rng]
    recorded = _recorded_points(store, since, stamp, grain)
    points = [_point(row) for row in recorded]
    return {
        "range": rng,
        "grain": grain,
        "points": points,
        "estimated": [False] * len(points),
        "estimate_note": None,
    }


def _recorded_points(store: Store, since: int, now: int, grain: str) -> List[Dict]:
    if grain == "hourly":
        return store.library_hourly_since(since)
    by_day = {}
    for row in store.library_daily_since(day_start(since)):
        by_day[int(row["day"])] = row
    for row in store.library_hourly_since(since):
        day = day_start(row["ts"])
        current = by_day.get(day)
        if current is None or row["ts"] >= current["ts"]:
            by_day[day] = row
    daily = [by_day[day] for day in sorted(by_day) if by_day[day]["ts"] >= since or day >= day_start(since)]
    if len(daily) < 2:
        hourly = store.library_hourly_since(since)
        if len(hourly) >= 2:
            return hourly
    return daily


def _estimate_points(cfg: Config, store: Store, since: int, first_real: Optional[int],
                     now: int, grain: str) -> List[Dict]:
    until = int(first_real) if first_real is not None else now
    if until <= since:
        return []
    events = _file_events(store)
    if not events:
        return []
    step = HOUR if grain == "hourly" else DAY
    start = hour_start(since) if grain == "hourly" else day_start(since)
    stamps = []
    cursor = start
    while cursor < until:
        if cursor >= since:
            stamps.append(cursor)
        cursor += step
    if not stamps:
        stamps = [since]
    # Single-pass O(S + E + R) cursor walk with one SQLite readings query.
    events.sort(key=lambda item: item[0])
    prior = store.reading_at_or_before(stamps[0])
    all_readings: List[Tuple[int, int, int]] = []
    if prior:
        all_readings.append((int(prior["ts"]), int(prior["used"]), int(prior["total"])))
    try:
        rows = store.history(stamps[0], max_points=5000)
        for ts_r, used_r, total_r in rows:
            if not all_readings or int(ts_r) > all_readings[-1][0]:
                all_readings.append((int(ts_r), int(used_r), int(total_r)))
    except Exception:
        pass
    latest = store.latest_reading() if not all_readings else None

    running = categories.empty()
    ev_idx = 0
    ev_len = len(events)
    rd_idx = 0
    rd_len = len(all_readings)
    current_reading = all_readings[0] if (all_readings and all_readings[0][0] <= stamps[0]) else None

    points = []
    for ts in stamps:
        while ev_idx < ev_len and events[ev_idx][0] <= ts:
            _added, kind, size = events[ev_idx]
            if kind in running:
                running[kind] += int(size)
            ev_idx += 1
        while rd_idx < rd_len and all_readings[rd_idx][0] <= ts:
            current_reading = all_readings[rd_idx]
            rd_idx += 1
        if current_reading is not None:
            used, total = current_reading[1], current_reading[2]
        elif latest:
            used, total = int(latest["used"]), int(latest["total"])
        else:
            used, total = sum(running.values()), 0
        split = categories.fit_used(running, used, absorb_unknown=False)
        row = {"ts": ts, "used": used, "total": total}
        row.update(split)
        points.append(row)
    return points


def _library_lists(cfg: Config, store: Store, now: int) -> Tuple[List[Dict], List[Dict]]:
    state = store.library_state() if store is not None else None
    if state and state.get("movies") is not None and state.get("synced_at") \
            and now - int(state["synced_at"]) < HOUR:
        return list(state["movies"] or []), list(state["series"] or [])
    movies = Radarr(cfg.radarr_url, cfg.radarr_api_key).movies()
    series = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).series()
    if store is not None:
        store.save_library_state(movies=movies, series=series)
    return movies, series


def _file_events(store: Store) -> List[Tuple[int, str, int]]:
    meta = store.library_meta() if store is not None else None
    stored = ((meta or {}).get("view") or {}).get("category_events")
    if isinstance(stored, list) and stored:
        events = [(int(row[0]), str(row[1]), int(row[2])) for row in stored if len(row) >= 3]
        events.sort(key=lambda item: item[0])
        return events
    state = store.library_state() if store is not None else None
    payloads = (state or {}).get("payloads") or {}
    stored = payloads.get("category_events.json")
    if isinstance(stored, list) and stored:
        events = [(int(row[0]), str(row[1]), int(row[2])) for row in stored if len(row) >= 3]
        events.sort(key=lambda item: item[0])
        return events
    from .preview.model import parse_ts
    movies = list((state or {}).get("movies") or [])
    series = list((state or {}).get("series") or [])
    events = []
    for movie in movies:
        info = movie.get("movieFile") or {}
        size = int(info.get("size") or movie.get("sizeOnDisk") or 0)
        added = parse_ts(info.get("dateAdded") or movie.get("added"))
        if size and added:
            events.append((added, "movies", size))
    for row in payloads.get("plex_movies.json") or []:
        size = int(row.get("bytes") or 0)
        added = parse_ts(row.get("added_at"))
        if size and added:
            events.append((added, "movies", size))
    for show in series:
        added = parse_ts(show.get("added"))
        size = tv_bytes([show])
        if size and added:
            events.append((added, "tv", size))
    space_view = payloads.get("space.json") or {}
    roots = space_view.get("roots") or {}
    seen_inodes = set()
    events.extend(categories.walk_events(roots.get("music") or [], "music", seen=seen_inodes))
    events.extend(categories.walk_events(roots.get("other") or [], "other", seen=seen_inodes))
    events.extend(categories.walk_events(space_view.get("downloads") or [], "downloads", seen=seen_inodes))
    junk = int((payloads.get("quota.json") or {}).get("junk_bytes") or 0)
    if junk:
        events.append((0, "junk", junk))
    events.sort(key=lambda item: item[0])
    return events


def _quota_pair(cfg: Config, store: Store) -> Tuple[int, int]:
    reading = store.latest_reading()
    if reading and (int(time.time()) - int(reading.get("ts") or 0)) < 2 * HOUR:
        return int(reading["used"]), int(reading["total"])
    try:
        live = read_usage(cfg.quota_command, cfg.filesystem, cfg.scan_path)
    except (QuotaError, OSError) as exc:
        if reading:
            log.warning("Quota unavailable, falling back to last reading: %s", exc)
            return int(reading["used"]), int(reading["total"])
        log.warning("Quota unavailable, skipping snapshot with unknown capacity: %s", exc)
        return 0, 0
    return int(live.used), int(live.total)


def _view_category_split(store: Optional[Store]) -> Optional[Dict[str, int]]:
    if store is None:
        return None
    meta = store.library_meta()
    cats = (((meta or {}).get("view") or {}).get("summary") or {}).get("categories") or []
    if not isinstance(cats, list) or not cats:
        return None
    found = {}
    for row in cats:
        if isinstance(row, dict) and row.get("key") in categories.KEYS:
            found[str(row["key"])] = max(int(row.get("bytes") or 0), 0)
    if "movies" not in found and "tv" not in found:
        return None
    split = categories.empty()
    for key in ("movies", "tv", "music", "downloads", "junk"):
        split[key] = found.get(key, 0)
    return split


def _has_store_category_split(store: Optional[Store]) -> bool:
    if _view_category_split(store) is not None:
        return True
    if store is None:
        return False
    state = store.library_state()
    quota = ((state or {}).get("payloads") or {}).get("quota.json") or {}
    return quota.get("movies_bytes") is not None


def _split_from_store(store: Store, movies: Optional[List[Dict]], series: Optional[List[Dict]],
                      used: int) -> Dict[str, int]:
    view_split = _view_category_split(store)
    if view_split is not None:
        split = dict(view_split)
        split["other"] = max(
            int(used) - split["movies"] - split["tv"] - split["music"] - split["downloads"] - split["junk"],
            0,
        )
        return split
    state = store.library_state() if store is not None else None
    quota = ((state or {}).get("payloads") or {}).get("quota.json") or {}
    if quota.get("movies_bytes") is not None:
        base = categories.from_quota(quota)
        split = categories.empty()
        for key in ("movies", "tv", "music", "downloads", "junk"):
            split[key] = max(int(base.get(key) or 0), 0)
        split["other"] = max(
            int(used) - split["movies"] - split["tv"] - split["music"] - split["downloads"] - split["junk"],
            0,
        )
        return split
    split = categories.empty()
    split["movies"] = movie_bytes(movies) if movies is not None else int(quota.get("movies_bytes") or 0)
    split["tv"] = tv_bytes(series) if series is not None else int(quota.get("tv_bytes") or 0)
    split["music"] = int(quota.get("music_bytes") or 0)
    split["downloads"] = int(quota.get("downloads_bytes") or 0)
    split["junk"] = int(quota.get("junk_bytes") or 0)
    split["other"] = max(int(used) - split["movies"] - split["tv"] - split["music"] - split["downloads"] - split["junk"], 0)
    return split


def _point(row: Dict) -> List[int]:
    split = {key: int(row.get(key) or 0) for key in categories.KEYS}
    return categories.point(int(row["ts"]), split, int(row["total"]))


def migrate_history(store: Store) -> bool:
    """Bump schema version and backfill category_events once, without overwriting real history."""
    if store is None:
        return False
    with _LOCK:
        if store.schema_version() >= categories.SCHEMA_VERSION:
            return False
        state = store.library_state() or {}
        payloads = state.get("payloads") or {}
        quota = payloads.get("quota.json") or {}
        if not quota:
            return False
        events = _file_events(store)
        if events and not payloads.get("category_events.json"):
            payloads = dict(payloads)
            payloads["category_events.json"] = [[added, kind, size] for added, kind, size in events]
            store.save_library_state(payloads=payloads)
        store.set_schema_version(categories.SCHEMA_VERSION)
        return True
