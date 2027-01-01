"""Sync the library into SQLite, then serve pages from that cache.

The hourly job reads movie and series lists plus one history page.
Library metadata refreshes when the UI is opened and stale, at the daily
reconcile hour, or on Refresh now. Page requests never call the services.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from . import categories, fixes, localdb, match, servarr, space, transmission, tvfiles
from .config import Config
from .preview import model
from .radarr import Radarr
from .servarr import ServiceError
from . import snapshots
from .snapshots import movie_bytes as radarr_bytes, split_other, tv_bytes as sonarr_bytes
from . import __version__
from .sonarr import Sonarr, attach_episode_files

EPISODE_CACHE_VERSION = 2
from .tautulli import Tautulli, _history_key

log = logging.getLogger("headroom.library")

_LOCK = threading.Lock()
_RUNNING_STORES = set()  # type: set
_INDEX = {"at": 0, "index": None}  # type: Dict[str, Any]
_WARM_LOCK = threading.Lock()
_WARMING_STORES = set()  # type: set
_WARM_AGAIN = {}  # type: Dict[str, Tuple[Config, Any, bool]]
_VIEW_LOCK = threading.Lock()
_VIEW_CACHE = {"store": None, "view": None, "ready": False}  # type: Dict[str, Any]


class LibraryError(RuntimeError):
    def __init__(self, service: str, message: str):
        self.service = service
        super().__init__(message)


def source_of(cfg: Config) -> str:
    if cfg.library_source in ("live", "fixture"):
        return cfg.library_source
    if cfg.tautulli_url and cfg.tautulli_api_key and cfg.sonarr_url and cfg.sonarr_api_key \
            and cfg.radarr_url and cfg.radarr_api_key:
        return "live"
    return "fixture"


def invalidate() -> None:
    with _LOCK:
        _INDEX["at"] = 0
        _INDEX["index"] = None
    model.clear_runtime()


def _store_key(store):
    if store is None:
        return None
    return (str(getattr(store, "path", "") or ""), id(store))


def publish_view(store, view: Optional[Dict[str, Any]]) -> None:
    """Swap the view page requests read. The rebuild itself never holds this lock."""
    with _VIEW_LOCK:
        _VIEW_CACHE["store"] = _store_key(store)
        _VIEW_CACHE["view"] = view
        _VIEW_CACHE["ready"] = True


def prune_deleted(store, deleted_ids, season_ids=None) -> None:
    """Immediately strip deleted IDs (and/or individual seasons) from the published view while background sync runs."""
    gone = {str(x) for x in (deleted_ids or ()) if x}
    gone_seasons = {str(x) for x in (season_ids or ()) if x}
    if (not gone and not gone_seasons) or store is None:
        return
    key = _store_key(store)
    with _VIEW_LOCK:
        if _VIEW_CACHE.get("store") != key or not _VIEW_CACHE.get("ready"):
            return
        current = _VIEW_CACHE.get("view")
        if not isinstance(current, dict):
            return
        updated = dict(current)
        if isinstance(current.get("entries"), list):
            new_entries = []
            for entry in current["entries"]:
                eid = str(entry.get("id") or "")
                if eid in gone:
                    continue
                if gone_seasons and isinstance(entry.get("seasons"), list):
                    kept_seasons = [s for s in entry["seasons"] if str(s.get("id") or "") not in gone_seasons]
                    if len(kept_seasons) != len(entry["seasons"]):
                        entry = dict(entry)
                        entry["seasons"] = kept_seasons
                new_entries.append(entry)
            updated["entries"] = new_entries
        if gone_seasons and isinstance(current.get("oversized"), list):
            updated["oversized"] = [o for o in current["oversized"] if str(o.get("id") or "") not in gone_seasons]
        if gone and isinstance(current.get("oversized"), list):
            base_oversized = updated.get("oversized", current["oversized"])
            updated["oversized"] = [o for o in base_oversized if str(o.get("id") or "") not in gone]
        look = current.get("look")
        if isinstance(look, dict) and gone:
            new_look = dict(look)
            for section in ("duplicates", "incomplete"):
                block = look.get(section)
                if isinstance(block, dict) and isinstance(block.get("items"), list):
                    kept_items = [it for it in block["items"] if str(it.get("id") or "") not in gone]
                    new_block = dict(block)
                    new_block["items"] = kept_items
                    new_block["count"] = len(kept_items)
                    if "bytes" in new_block:
                        new_block["bytes"] = sum(int(it.get("bytes") or 0) for it in kept_items)
                    new_look[section] = new_block
            updated["look"] = new_look
        _VIEW_CACHE["view"] = updated


def _remember_saved_view(store, view: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Keep a loaded saved view unless a rebuild has already published one."""
    key = _store_key(store)
    with _VIEW_LOCK:
        if _VIEW_CACHE.get("store") == key and _VIEW_CACHE.get("ready"):
            return _VIEW_CACHE.get("view")
        _VIEW_CACHE["store"] = key
        _VIEW_CACHE["view"] = view
        _VIEW_CACHE["ready"] = True
        return view


def _discard_fixture_view(store) -> None:
    log.error("Saved library view looks like sample data; discarding it")
    publish_view(store, None)
    if store is not None:
        store.save_library_state(view=None)


def _users_from_payloads(payloads: Optional[Dict[str, Any]]) -> List[str]:
    rows = _payload_rows(payloads, "get_users_table.json")
    return model.user_names(rows)


def settings_users(cfg: Config, store=None) -> List[str]:
    """Users for the key-user picker. Live pages do not load fixture users."""
    if source_of(cfg) != "live":
        return model.known_users()
    view = published_view(store) or {}
    if view.get("known_users") is not None:
        return list(view.get("known_users") or [])
    if store is None:
        return []
    state = store.library_state() or {}
    return _users_from_payloads(state.get("payloads"))


def published_view(store) -> Optional[Dict[str, Any]]:
    """Return the in-memory view, loading the saved copy once if needed."""
    if store is None:
        return None
    key = _store_key(store)
    with _VIEW_LOCK:
        if _VIEW_CACHE.get("store") == key and _VIEW_CACHE.get("ready"):
            return _VIEW_CACHE.get("view")
    meta = store.library_meta() or {}
    view = meta.get("view")
    if view_looks_like_fixture(view):
        _discard_fixture_view(store)
        return None
    if view and view.get("entries") is not None:
        return _remember_saved_view(store, view)
    return _remember_saved_view(store, None)


def prime_saved_view(cfg: Config, store=None) -> None:
    """Load the last good saved view before the server accepts requests."""
    if source_of(cfg) != "live" or store is None:
        return
    published_view(store)


def _warm_key(store) -> str:
    return str(getattr(store, "path", id(store)))


def start_warm(cfg: Config, store=None, force: bool = False, migrate: bool = True) -> None:
    """Rebuild or load the derived view off the request path."""
    if source_of(cfg) != "live" or store is None:
        return
    key = _warm_key(store)
    with _WARM_LOCK:
        if key in _WARMING_STORES:
            prev = _WARM_AGAIN.get(key)
            _WARM_AGAIN[key] = (
                cfg,
                store,
                bool((prev[2] if prev else False) or force),
                bool((prev[3] if prev else False) or migrate),
            )
            return
    threading.Thread(target=warm_library, args=(cfg, store, force, migrate), name="library-warm", daemon=True).start()


def warm_library(cfg: Config, store, force: bool = False, migrate: bool = True) -> None:
    """Load the saved page view, and rebuild it when the saved copy is stale."""
    key = _warm_key(store)
    with _WARM_LOCK:
        if key in _WARMING_STORES:
            prev = _WARM_AGAIN.get(key)
            _WARM_AGAIN[key] = (
                cfg,
                store,
                bool((prev[2] if prev else False) or force),
                bool((prev[3] if prev else False) or migrate),
            )
            return
        _WARMING_STORES.add(key)
        _WARM_AGAIN.pop(key, None)
    started = time.time()
    try:
        meta_started = time.time()
        meta = store.library_meta() or {}
        log.info("Library warm-up: page state loaded in %.2fs", time.time() - meta_started)
        view = meta.get("view")
        if view_looks_like_fixture(view):
            _discard_fixture_view(store)
            view = None
        scan_dirty = meta.get("dirty") == "scan"
        if force or scan_dirty or not _view_fresh(view):
            if not meta.get("has_payloads"):
                log.info("Library warm-up: no library snapshot yet")
                return
            build_started = time.time()
            payloads = load_payloads(store)
            view = _build_view(payloads, int(time.time()), store, cfg)
            if view is not None:
                publish_view(store, view)
                updates: Dict[str, Any] = {"view": view}
                if scan_dirty:
                    updates["dirty"] = None
                store.save_library_state(**updates)
            log.info("Library warm-up: view rebuilt in %.2fs", time.time() - build_started)
        elif not store.item_watch_ready() and meta.get("has_payloads"):
            watch_started = time.time()
            _build_view(load_payloads(store), int(time.time()), store, cfg)
            log.info("Library warm-up: item history ready in %.2fs", time.time() - watch_started)
        if migrate and store is not None:
            snapshots.migrate_history(store)
        index_started = time.time()
        try:
            cached_index(cfg, store)
            log.info("Library warm-up: poster index ready in %.2fs", time.time() - index_started)
        except LibraryError:
            log.info("Library warm-up: poster index skipped")
        log.info("Library warm-up finished in %.2fs", time.time() - started)
    except Exception:
        log.exception("Library warm-up failed after %.2fs", time.time() - started)
    finally:
        with _WARM_LOCK:
            _WARMING_STORES.discard(key)
            again = _WARM_AGAIN.pop(key, None)
        if again is not None:
            start_warm(again[0], again[1], force=again[2], migrate=again[3])


def _view_ready(view: Optional[Dict[str, Any]]) -> bool:
    return bool(view) and bool(view.get("chart")) and "category_events" in (view or {})


def _view_fresh(view: Optional[Dict[str, Any]]) -> bool:
    saved_app = (view or {}).get("app_version")
    if saved_app and saved_app != __version__:
        return False
    return (_view_ready(view) and (view or {}).get("watch_version") == model.WATCH_VERSION
            and not view_looks_like_fixture(view))


_FIXTURE_TITLES = {
    "Harbor Frequency", "Paper Satellites", "Copper Lanterns",
    "The Glass Harbor", "The Lantern District",
}


def view_looks_like_fixture(view: Optional[Dict[str, Any]]) -> bool:
    """True when a saved view is the bundled sample library, not the live one."""
    if not view:
        return False
    for entry in view.get("entries") or []:
        path = str(entry.get("path") or "")
        if path.startswith("/home/preview/"):
            return True
    titles = {entry.get("title") for entry in view.get("entries") or []}
    if len(titles & _FIXTURE_TITLES) >= 3:
        return True
    look = view.get("look") or {}
    music = look.get("music") or {}
    names = {str(item.get("name") or "") for item in (look.get("incomplete") or {}).get("items") or []}
    return int(music.get("count") or 0) == 3184 and (
        "harbour-notes-s02.mkv.part" in names
        or "Star.Wars.Episode.III.Revenge.of.the.Sith.2005.2160p.UHD.BluRay.REMUX.HDR.TrueHD.7.1.mkv.part" in names
    )


def _library_counts(view: Optional[Dict[str, Any]]) -> Tuple[int, int]:
    films = shows = 0
    for entry in (view or {}).get("entries") or []:
        if entry.get("kind") == "movie":
            films += 1
        elif entry.get("kind") == "show":
            shows += 1
    return films, shows


def view_is_acceptable(view: Optional[Dict[str, Any]], previous: Optional[Dict[str, Any]]) -> bool:
    if not _view_ready(view) or view_looks_like_fixture(view):
        return False
    if not previous or not _view_ready(previous) or view_looks_like_fixture(previous):
        return True
    prev_films, prev_shows = _library_counts(previous)
    films, shows = _library_counts(view)
    if prev_films and films < prev_films * 0.7:
        return False
    if prev_shows and shows < prev_shows * 0.7:
        return False
    return True


def activate(cfg: Config, store=None) -> str:
    """Point the view model at fixtures or at the last stored library.

    Never contacts Tautulli, Sonarr or Radarr. A stale view is served as-is
    while a background warm-up rebuilds it.
    """
    mode = source_of(cfg)
    if mode == "fixture":
        model.set_live(False)
        model.clear_runtime()
        model.use_runtime(None, None)
        return mode
    model.set_live(True)
    view = published_view(store)
    if not _view_fresh(view):
        start_warm(cfg, store)
    if view and view.get("entries") is not None:
        model.use_runtime(None, int(time.time()), view)
        return mode
    state = store.library_meta() if store is not None else None
    if state and state.get("has_payloads"):
        raise LibraryError("Library", "Still loading your library")
    if state and state.get("error"):
        raise LibraryError("Library", state["error"])
    raise LibraryError("Library", "The library has not been synced yet.")


def _item_watch_rows(page: Dict[str, Any]) -> Dict[str, List]:
    rows = {}
    for entry in page.get("entries") or []:
        if entry.get("id"):
            rows[str(entry["id"])] = list(entry.get("watchers") or [])
        for season in entry.get("seasons") or []:
            if season.get("id"):
                rows[str(season["id"])] = list(season.get("watchers") or entry.get("watchers") or [])
    for item in page.get("oversized") or []:
        if item.get("id"):
            rows[str(item["id"])] = list(item.get("watchers") or [])
    return rows


_BUILD_LOCK = threading.Lock()
_DROP_PENDING_LOCK = threading.Lock()
_DROP_PENDING = {}  # type: Dict[str, Tuple[int, int]]


def _build_view(payloads: Dict[str, Any], now: int, store=None, cfg: Optional[Config] = None) -> Optional[Dict[str, Any]]:
    """Build a view from these payloads only. Page requests cannot change this state."""
    with _BUILD_LOCK:
        previous = None
        if store is not None:
            previous = (store.library_meta() or {}).get("view")
        model.set_live(True)
        payloads = _with_disk_movies(cfg, store, dict(payloads or {}))
        payloads = _with_tv_files(payloads)
        if cfg is not None:
            payloads["season_overrides.json"] = _season_overrides(cfg)
        from . import fixes
        payloads["library_fixes"] = fixes.enrich_warnings(cfg, store, fixes.detect(payloads, getattr(cfg, "library_path_map", None)))
        model.use_runtime(payloads, int(now))
        if cfg is not None:
            model._RUNTIME["settings"] = {
                "h264_min_bytes": int(cfg.h264_min_gb * (1024 ** 3)),
                "h264_min_saving": int(cfg.h264_min_saving_gb * (1024 ** 3)),
                "h264_min_ratio": float(cfg.h264_min_ratio),
            }
        page = model.page_data()
        watch = _item_watch_rows(page)
        view = model.strip_play_history(page)
        view["inactive_names"] = sorted(model._inactive_names())
        view["known_users"] = model.known_users()
        view["category_events"] = payloads.get("category_events.json") or []
        view["space_roots"] = (payloads.get("space.json") or {}).get("roots") or {}
        view["library_fixes"] = payloads.get("library_fixes") or {"count": 0, "bytes": 0, "groups": []}
        store_key = str(getattr(store, "path", id(store))) if store is not None else ""
        acceptable = view_is_acceptable(view, previous)
        if not acceptable and _view_ready(view) and not view_looks_like_fixture(view) and store_key:
            counts = _library_counts(view)
            with _DROP_PENDING_LOCK:
                prev_pending = _DROP_PENDING.get(store_key)
                if prev_pending == counts:
                    _DROP_PENDING.pop(store_key, None)
                    acceptable = True
                    log.warning("Accepting consistent smaller library view (%d films, %d shows) on second sync",
                                counts[0], counts[1])
                else:
                    _DROP_PENDING[store_key] = counts
        elif acceptable and store_key:
            with _DROP_PENDING_LOCK:
                _DROP_PENDING.pop(store_key, None)
        if not acceptable:
            films, shows = _library_counts(view)
            log.error(
                "Rejected rebuilt library view (%d films, %d shows); keeping the last good view",
                films, shows,
            )
            if previous and view_is_acceptable(previous, None):
                return previous
            return None
        if store is not None:
            store.replace_item_watch(watch)
        return view


def load_payloads(store) -> Dict[str, Any]:
    state = store.library_state() if store is not None else None
    if state and state.get("payloads"):
        return state["payloads"]
    if state and state.get("error"):
        raise LibraryError("Library", state["error"])
    raise LibraryError("Library", "The library has not been synced yet.")


def snapshot(cfg: Config, store=None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    payloads = load_payloads(store)
    return payloads, cached_index(cfg, store)


def cached_index(cfg: Config, store=None) -> Dict[str, Any]:
    if store is not None:
        stored = store.poster_index()
        if stored and stored.get("movies") is not None:
            stored = dict(stored)
            stored["movies"] = {int(key): value for key, value in (stored.get("movies") or {}).items()}
            stored["series"] = {int(key): value for key, value in (stored.get("series") or {}).items()}
            return stored
    state = store.library_state() if store is not None else None
    if not state or state.get("movies") is None:
        raise LibraryError("Library", (state or {}).get("error") or "The library has not been synced yet.")
    movies = state["movies"] or []
    series = state["series"] or []
    thumbs = {}
    payloads = state.get("payloads") or {}
    for movie in movies:
        if movie.get("_thumb"):
            thumbs["movie-%s" % movie["id"]] = movie["_thumb"]
    for show in series:
        if show.get("_thumb"):
            thumbs["show-%s" % show["id"]] = show["_thumb"]
    plex_movies = {}
    for row in ((state.get("payloads") or {}).get("plex_movies.json") or []):
        plex_movies[str(row.get("id"))] = row
        if row.get("thumb"):
            thumbs[str(row.get("id"))] = row["thumb"]
    index = {
        "movies": {int(m["id"]): m for m in movies},
        "series": {int(s["id"]): s for s in series},
        "plex_movies": plex_movies,
        "episode_files": {},
        "torrents": (payloads.get("_torrents") or []),
        "thumbs": thumbs,
    }
    if store is not None:
        store.save_library_state(poster_index=index)
    return index


def sync_status(cfg: Config, store) -> Dict[str, Any]:
    if source_of(cfg) != "live" or store is None:
        return {"live": False, "label": "", "tip": "", "can_refresh": False, "synced_at": None,
                "history_incomplete": False, "running": False}
    state = store.library_meta() or {}
    synced = state.get("synced_at")
    label = "Not synced yet" if not synced else "Synced %s" % model.format_ago(int(synced))
    bits = []
    if state.get("kind"):
        bits.append("%s sync" % state["kind"])
    if state.get("calls") is not None:
        bits.append("%s calls" % state["calls"])
    if state.get("duration") is not None:
        bits.append("%.1fs" % float(state["duration"]))
    if state.get("error"):
        bits.append(state["error"])
    if state.get("history_source"):
        bits.append("History from %s." % state["history_source"])
    if state.get("plex_source"):
        bits.append("Paths from %s." % state["plex_source"])
    bits.append(
        "Hourly snapshot. Library refresh when this page is opened and the last "
        "refresh is older than %d min. Full reconcile at %s." % (
            max(1, cfg.library_ui_seconds // 60), cfg.library_reconcile_at))
    refresh_at = int(state.get("refresh_at") or 0)
    run_key = _warm_key(store) if store is not None else ""
    with _LOCK:
        running = run_key in _RUNNING_STORES if run_key else bool(_RUNNING_STORES)
    can = (time.time() - refresh_at) >= cfg.library_refresh_seconds and not running
    return {
        "live": True, "label": label, "tip": " ".join(bits),
        "can_refresh": can, "synced_at": synced, "error": state.get("error"),
        "calls": state.get("calls"), "duration": state.get("duration"),
        "history_incomplete": False, "running": running,
    }


def due(cfg: Config, store, now: Optional[int] = None) -> bool:
    return hourly_due(cfg, store, now)


def hourly_due(cfg: Config, store, now: Optional[int] = None) -> bool:
    stamp = int(now if now is not None else time.time())
    state = store.library_meta() or {}
    if state.get("next_at") and stamp < int(state["next_at"]) and state.get("error"):
        return False
    if not state.get("hourly_at"):
        return True
    return stamp - int(state["hourly_at"]) >= cfg.library_hourly_seconds


def daily_due(cfg: Config, store, now: Optional[int] = None) -> bool:
    stamp = int(now if now is not None else time.time())
    state = store.library_meta() or {}
    if state.get("next_at") and stamp < int(state["next_at"]) and state.get("error"):
        return False
    local = time.localtime(stamp)
    today = time.strftime("%Y-%m-%d", local)
    if state.get("daily_day") == today:
        return False
    hour, minute = [int(part) for part in cfg.library_reconcile_at.split(":")]
    return (local.tm_hour, local.tm_min) >= (hour, minute)


def maybe_ui_refresh(cfg: Config, store) -> None:
    """Start a background library refresh if the cached copy is stale. Never blocks the page."""
    if source_of(cfg) != "live" or store is None:
        return
    run_key = _warm_key(store)
    with _LOCK:
        if run_key in _RUNNING_STORES:
            return
    state = store.library_meta() or {}
    if state.get("error") and state.get("next_at") and time.time() < int(state["next_at"]):
        return
    library_at = state.get("library_at")
    stale = (not library_at) or (time.time() - int(library_at) >= cfg.library_ui_seconds)
    if state.get("has_payloads") and not stale and not state.get("dirty"):
        return
    if not state.get("has_payloads") and not stale and state.get("error"):
        return
    threading.Thread(target=_ui_job, args=(cfg, store), name="library-ui", daemon=True).start()


def _ui_job(cfg: Config, store) -> None:
    try:
        sync(cfg, store, full=False)
    except LibraryError as exc:
        log.warning("Library refresh after opening the UI failed: %s", exc)
    except Exception:
        log.exception("Library refresh after opening the UI failed")


def request_refresh(cfg: Config, store) -> Dict[str, Any]:
    run_key = _warm_key(store)
    with _LOCK:
        if run_key in _RUNNING_STORES:
            raise LibraryError("Library", "A library sync is already running.")
        state = store.library_meta() or {}
        last = int(state.get("refresh_at") or 0)
        wait = cfg.library_refresh_seconds - (time.time() - last)
        if wait > 0:
            raise LibraryError("Library", "Refresh is limited to once a minute. Try again in %d seconds." % int(wait + 0.5))
    store.save_library_state(refresh_at=int(time.time()))
    threading.Thread(target=_refresh_job, args=(cfg, store), name="library-refresh", daemon=True).start()
    return {"ok": True, "started": True}


def _refresh_job(cfg: Config, store) -> None:
    try:
        sync(cfg, store, full=False, force=True)
    except Exception:
        log.exception("Manual library refresh failed")


def _marks(movies: List[Dict], series: List[Dict], store) -> Dict[str, Any]:
    latest = store.history_latest_key() if store is not None else ""
    return {
        "movie_count": len(movies),
        "movie_bytes": sum(int(movie.get("sizeOnDisk") or 0) for movie in movies),
        "series_count": len(series),
        "series_bytes": sonarr_bytes(series),
        "history_latest": latest,
    }


def _same_matches(before: List[Dict], after: List[Dict]) -> bool:
    def marks(rows):
        return sorted(
            (int(row["id"]), str(row.get("_thumb") or ""), str(row.get("_plex_key") or ""))
            for row in rows
        )
    return marks(before) == marks(after)


def _unchanged(state: Dict, movies: List[Dict], series: List[Dict], latest: str) -> bool:
    marks = _marks(movies, series, None)
    return (
        state.get("movie_count") == marks["movie_count"]
        and state.get("movie_bytes") == marks["movie_bytes"]
        and state.get("series_count") == marks["series_count"]
        and state.get("series_bytes") == marks["series_bytes"]
        and (state.get("history_latest") or "") == latest
    )


def _has_pending_metadata(cfg: Config, store, state: Dict, movies_media: List[Dict], shows_media: List[Dict]) -> bool:
    if cfg.library_metadata_budget <= 0 or localdb.detect_plex(cfg.plex_db_path):
        return False
    matched = {str(m.get("_plex_key") or "") for m in (state.get("movies") or [])}
    matched.update(str(s.get("_plex_key") or "") for s in (state.get("series") or []))
    for row in list(movies_media or []) + list(shows_media or []):
        key = str((row or {}).get("rating_key") or "")
        if key and key not in matched and _metadata_due(store.plex_meta(key), cfg):
            return True
    return False


def hourly(cfg: Config, store, now: Optional[int] = None) -> Dict[str, Any]:
    """Movie list and series list, plus history when the API is the source. Then the snapshot."""
    if source_of(cfg) != "live":
        return {"ok": True, "calls": 0, "duration": 0, "kind": "fixture"}
    run_key = _warm_key(store)
    with _LOCK:
        if run_key in _RUNNING_STORES:
            return {"ok": False, "calls": 0, "duration": 0, "kind": "busy"}
        _RUNNING_STORES.add(run_key)
    started = time.time()
    servarr.begin_count()
    state = dict(store.library_state() or {})
    try:
        movies = Radarr(cfg.radarr_url, cfg.radarr_api_key).movies()
        _reuse_collections(movies, state.get("movies") or [])
        series = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).series()
        payloads_before = state.get("payloads") or {}
        episode_cache_before = {
            k: dict(v) if isinstance(v, dict) else v
            for k, v in (payloads_before.get("sonarr_episodes.json") or {}).items()
        } if isinstance(payloads_before.get("sonarr_episodes.json"), dict) else (payloads_before.get("sonarr_episodes.json") or {})
        episode_cache = _refresh_episode_cache(
            Sonarr(cfg.sonarr_url, cfg.sonarr_api_key), series,
            episode_cache_before, full=False)
        tautulli = Tautulli(cfg.tautulli_url, cfg.tautulli_api_key)
        page, history_done = _pull_history(cfg, store, tautulli, incremental_only=bool(state.get("history_complete")))
        latest = store.history_latest_key()
        payloads = dict(state.get("payloads") or {}) if state.get("payloads") is not None else None
        movies_media = _payload_rows(payloads, "get_library_media_info_movies.json")
        shows_media = _payload_rows(payloads, "get_library_media_info_shows.json")
        meta_before = servarr.call_count()
        stamp = int(now if now is not None else time.time())
        if (bool(state.get("movies") is not None)
                and _unchanged(state, movies, series, latest)
                and not page
                and episode_cache == episode_cache_before
                and not _has_pending_metadata(cfg, store, state, movies_media, shows_media)):
            snapshots.capture(cfg, store, stamp, movies=movies, series=series)
            calls = servarr.call_count()
            duration = time.time() - started
            store.save_library_state(
                hourly_at=stamp, kind="hourly", calls=calls,
                duration=round(duration, 2), error=None, failures=0, next_at=None,
            )
            log.info("Hourly job finished in %.1fs with %d calls; library unchanged", duration, calls)
            return {"ok": True, "calls": calls, "duration": duration, "kind": "hourly", "unchanged": True}
        if movies_media or shows_media:
            movies_media, shows_media, plex_source, plex_items, plex_sections = _enrich_from_plex(
                cfg, movies_media, shows_media)
            store.save_library_state(plex_source=plex_source)
            payloads, movies, series = _assemble(
                cfg, store, tautulli, movies, series, movies_media, shows_media,
                _payload_rows(payloads, "get_users_table.json"),
                ((payloads or {}).get("get_libraries.json") or {}).get("response", {}).get("data") or [],
                history_done,
                (payloads or {}).get("torrents.json"),
                (payloads or {}).get("_torrents"),
                plex_items, plex_sections,
                episode_cache=episode_cache,
            )
            payloads["sonarr_episodes.json"] = _attach_plex_file_meta(episode_cache, plex_items, cfg.library_path_map)
            payloads["sonarr_files.json"] = _sonarr_files_from_cache(payloads["sonarr_episodes.json"])
        elif page and payloads and payloads.get("get_history.json"):
            payloads["get_history.json"] = _wrap(store.history_rows())
            flags = dict(payloads.get("preview_flags.json") or {})
            flags["history_incomplete"] = False
            payloads["preview_flags.json"] = flags
            payloads["sonarr_episodes.json"] = episode_cache
        elif payloads is not None:
            payloads["sonarr_episodes.json"] = episode_cache
        meta_calls = servarr.call_count() - meta_before
        unchanged = (
            bool(state.get("movies") is not None)
            and _unchanged(state, movies, series, latest)
            and _same_matches(state.get("movies") or [], movies)
            and _same_matches(state.get("series") or [], series)
            and not page
            and meta_calls == 0
            and episode_cache == episode_cache_before
        )
        if unchanged:
            snapshots.capture(cfg, store, stamp, movies=movies, series=series)
            calls = servarr.call_count()
            duration = time.time() - started
            store.save_library_state(
                hourly_at=stamp, kind="hourly", calls=calls,
                duration=round(duration, 2), error=None, failures=0, next_at=None,
            )
            log.info("Hourly job finished in %.1fs with %d calls; library unchanged", duration, calls)
            return {"ok": True, "calls": calls, "duration": duration, "kind": "hourly", "unchanged": True}
        marks = _marks(movies, series, store)
        view = _build_view(payloads or {}, stamp, store, cfg)
        if view is not None:
            publish_view(store, view)
        calls = servarr.call_count()
        duration = time.time() - started
        store.save_library_state(
            payloads=payloads, movies=movies, series=series,
            hourly_at=stamp, kind="hourly",
            calls=calls, duration=round(duration, 2), error=None, failures=0,
            next_at=None, dirty="library",
            history_complete=1 if history_done else 0,
            view=view,
            **marks
        )
        snapshots.capture(cfg, store, stamp, movies=movies, series=series)
        log.info("Hourly job finished in %.1fs with %d calls", duration, calls)
        return {"ok": True, "calls": calls, "duration": duration, "kind": "hourly", "unchanged": False}
    except ServiceError as exc:
        duration = time.time() - started
        calls = servarr.call_count()
        failures = int(state.get("failures") or 0) + 1
        backoff = min(cfg.library_hourly_seconds, 60 * (2 ** min(failures, 4)))
        store.save_library_state(
            error=str(exc), failures=failures, calls=calls,
            duration=round(duration, 2), next_at=int(time.time()) + backoff, kind="hourly",
        )
        log.warning("Hourly job failed after %d calls in %.1fs: %s", calls, duration, exc)
        raise LibraryError(exc.service, str(exc)) from None
    finally:
        with _LOCK:
            _RUNNING_STORES.discard(run_key)


def mark_dirty(store, reason: str) -> None:
    store.save_library_state(dirty=reason)


def targeted(cfg: Config, store, source: str) -> Dict[str, Any]:
    """Small sync after a webhook: one list, or one history page."""
    if source_of(cfg) != "live":
        return {"ok": True, "calls": 0, "kind": "fixture"}
    run_key = _warm_key(store)
    busy = False
    with _LOCK:
        if run_key in _RUNNING_STORES:
            busy = True
        else:
            _RUNNING_STORES.add(run_key)
    if busy:
        store.save_library_state(dirty=source)
        return {"ok": False, "calls": 0, "kind": "busy"}
    started = time.time()
    servarr.begin_count()
    try:
        state = store.library_state() or {}
        movies = list(state.get("movies") or [])
        series = list(state.get("series") or [])
        new_movies = None
        new_series = None
        if source == "radarr":
            new_movies = Radarr(cfg.radarr_url, cfg.radarr_api_key).movies()
            _reuse_collections(new_movies, state.get("movies") or [])
            movies = new_movies
        elif source == "sonarr":
            new_series = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).series()
            series = new_series
        else:
            known = store.history_ids()
            page = Tautulli(cfg.tautulli_url, cfg.tautulli_api_key).history(known or None, max_pages=1)
            if page:
                store.add_history(page)
        marks = _marks(movies, series, store)
        calls = servarr.call_count()
        duration = time.time() - started
        store.save_library_state(
            movies=new_movies if new_movies is not None else state.get("movies"),
            series=new_series if new_series is not None else state.get("series"),
            dirty="library", kind="webhook", calls=calls, duration=round(duration, 2),
            **marks
        )
        log.info("Webhook %s sync finished in %.1fs with %d calls", source, duration, calls)
        return {"ok": True, "calls": calls, "duration": duration, "kind": "webhook"}
    except ServiceError as exc:
        calls = servarr.call_count()
        log.warning("Webhook %s sync failed after %d calls: %s", source, calls, exc)
        store.save_library_state(dirty=source, error=str(exc), calls=calls, kind="webhook")
        raise LibraryError(exc.service, str(exc)) from None
    finally:
        with _LOCK:
            _RUNNING_STORES.discard(run_key)


def sync(cfg: Config, store, full: Optional[bool] = None, force: bool = False) -> Dict[str, Any]:
    """Fetch services sequentially and store the library. Returns call count and duration."""
    if source_of(cfg) != "live":
        return {"ok": True, "calls": 0, "duration": 0, "kind": "fixture"}
    run_key = _warm_key(store)
    with _LOCK:
        if run_key in _RUNNING_STORES:
            return {"ok": False, "calls": 0, "duration": 0, "kind": "busy"}
        _RUNNING_STORES.add(run_key)
    started = time.time()
    servarr.begin_count()
    state = store.library_state() or {}
    if full is None:
        full = False
    kind = "full" if full else "library"
    try:
        payloads, movies, series = _sync(cfg, store, full)
        duration = time.time() - started
        calls = servarr.call_count()
        now = int(time.time())
        marks = _marks(movies, series, store)
        view = _build_view(payloads, now, store, cfg)
        if view is not None:
            publish_view(store, view)
        store.save_library_state(
            payloads=payloads, movies=movies, series=series, synced_at=now,
            library_at=now, full_at=now if full else state.get("full_at"),
            daily_day=time.strftime("%Y-%m-%d") if full else state.get("daily_day"),
            kind=kind, calls=calls, duration=round(duration, 2), error=None,
            failures=0, next_at=None, dirty=None, view=view, **marks
        )
        invalidate()
        if view is not None:
            from . import replace
            replace.clear_stale_failures(store)
        snapshots.migrate_history(store)
        start_warm(cfg, store, migrate=False)
        log.info("Library %s sync finished in %.1fs with %d calls", kind, duration, calls)
        return {"ok": True, "calls": calls, "duration": duration, "kind": kind}
    except ServiceError as exc:
        duration = time.time() - started
        calls = servarr.call_count()
        failures = int(state.get("failures") or 0) + 1
        backoff = min(cfg.library_hourly_seconds, 60 * (2 ** min(failures, 4)))
        store.save_library_state(
            error=str(exc), failures=failures, calls=calls,
            duration=round(duration, 2), next_at=int(time.time()) + backoff, kind=kind,
        )
        log.warning("Library %s sync failed after %d calls in %.1fs: %s",
                    kind, calls, duration, exc)
        raise LibraryError(exc.service, str(exc)) from None
    finally:
        with _LOCK:
            _RUNNING_STORES.discard(run_key)


def _sync(cfg: Config, store, full: bool) -> Tuple[Dict[str, Any], List[Dict], List[Dict]]:
    tautulli = Tautulli(cfg.tautulli_url, cfg.tautulli_api_key)
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)

    movies = radarr.movies()
    for movie in movies:
        if movie.get("movieFile") and not movie.get("hasFile"):
            movie["hasFile"] = True
    _fill_collections(radarr, movies)
    series = sonarr.series()
    previous = ((store.library_state() or {}).get("payloads") or {}).get("sonarr_episodes.json") or {}
    episode_cache = _refresh_episode_cache(sonarr, series, previous, full=full)

    libraries = tautulli.libraries()
    movies_media = []  # type: List[Dict]
    shows_media = []  # type: List[Dict]
    for lib in libraries:
        kind = str(lib.get("section_type") or "")
        section = lib.get("section_id")
        if kind == "movie":
            movies_media.extend(tautulli.library_media(section))
        elif kind == "show":
            shows_media.extend(tautulli.library_media(section))

    users = _load_users(cfg, tautulli)
    _cache_avatars(cfg, tautulli, users)
    movies_media, shows_media, plex_source, plex_items, plex_sections = _enrich_from_plex(cfg, movies_media, shows_media)
    _fresh, history_done = _pull_history(cfg, store, tautulli, incremental_only=bool((store.library_state() or {}).get("history_complete")))
    store.save_library_state(plex_source=plex_source)
    torrents, torrent_rows = _torrent_flags(cfg, movies, series, store)
    remember_plex_server_id(cfg, tautulli)
    payloads, movies, series = _assemble(
        cfg, store, tautulli, movies, series, movies_media, shows_media,
        users, libraries, history_done, torrents, torrent_rows, plex_items,
        plex_sections, episode_cache=episode_cache)
    payloads["sonarr_episodes.json"] = _attach_plex_file_meta(episode_cache, plex_items, cfg.library_path_map)
    payloads["sonarr_files.json"] = _sonarr_files_from_cache(payloads["sonarr_episodes.json"])
    return payloads, movies, series


def _series_fingerprint(show: Dict) -> List:
    seasons = []
    for season in show.get("seasons") or []:
        stats = season.get("statistics") or {}
        seasons.append([
            season.get("seasonNumber"), stats.get("episodeFileCount"),
            stats.get("episodeCount"), stats.get("totalEpisodeCount"),
            stats.get("nextAiring"), stats.get("previousAiring"), stats.get("sizeOnDisk"),
        ])
    return [show.get("status"), seasons]


def _summarise_episodes(episodes: List[Dict], fingerprint, now: int, series_runtime=0) -> Dict[str, Any]:
    seasons = {}
    for episode in episodes or []:
        number = int(episode.get("seasonNumber") or 0)
        if number <= 0:
            continue
        slot = seasons.setdefault(str(number), {"first": None, "last": None, "unaired": 0, "more_due": False})
        stamp = episode.get("airDateUtc") or episode.get("airDate")
        try:
            ts = model.parse_ts(stamp) if stamp else None
        except ValueError:
            ts = None
        if ts is not None and ts <= now:
            if slot["first"] is None or ts < slot["first"]:
                slot["first"] = ts
            if slot["last"] is None or ts > slot["last"]:
                slot["last"] = ts
        elif ts is not None and ts > now:
            slot["unaired"] += 1
            slot["more_due"] = True
    paths = []
    file_meta = []
    for episode in episodes or []:
        info = episode.get("episodeFile") or {}
        path = match.norm_path(info.get("path") or "")
        if not path:
            continue
        paths.append(path)
        media = info.get("mediaInfo") or {}
        quality = ((info.get("quality") or {}).get("quality")) or {}
        hdr = media.get("videoDynamicRangeType") or media.get("videoDynamicRange") or ""
        file_meta.append({
            "path": path,
            "bytes": int(info.get("size") or 0),
            "season": int(episode.get("seasonNumber") or 0),
            "episode": int(episode.get("episodeNumber") or 0),
            "resolution": quality.get("resolution") or "",
            "runtime": media.get("runTime") or "",
            "episode_runtime": episode.get("runtime") or series_runtime or 0,
            "codec": media.get("videoCodec") or "",
            "hdr": hdr,
            "quality": quality.get("name") or "",
        })
    return {
        "version": EPISODE_CACHE_VERSION,
        "fingerprint": fingerprint, "fetched_at": now, "seasons": seasons,
        "files": paths, "file_meta": file_meta,
    }


def _refresh_episode_cache(sonarr: Sonarr, series: List[Dict], previous: Dict, full: bool) -> Dict:
    """Episode air dates, one Sonarr call per series whose files or airing changed.

    A series whose statistics match the cache is left alone, unless a full sync
    finds the cache older than a day.
    """
    cache = dict(previous or {})
    now = int(time.time())
    keep = set()
    for show in series or []:
        sid = str(show.get("id") or "")
        if not sid:
            continue
        keep.add(sid)
        fingerprint = _series_fingerprint(show)
        old = cache.get(sid) or {}
        stale = now - int(old.get("fetched_at") or 0) >= 86400
        if (old.get("version") == EPISODE_CACHE_VERSION
                and old.get("fingerprint") == fingerprint and old.get("seasons") is not None
                and old.get("files") is not None and old.get("file_meta") is not None
                and not (full and stale)):
            continue
        try:
            episodes = sonarr.episodes(int(show["id"]), include_file=True)
            episodes = attach_episode_files(sonarr, int(show["id"]), episodes)
        except ServiceError as exc:
            log.warning("Sonarr episodes for %s failed: %s", sid, exc)
            continue
        cache[sid] = _summarise_episodes(episodes, fingerprint, now, show.get("runtime") or 0)
        _copy_plex_fields(old, cache[sid])
    for sid in list(cache):
        if sid not in keep:
            cache.pop(sid, None)
    return cache


def _payload_rows(payloads, name: str) -> List[Dict]:
    if not payloads:
        return []
    data = ((payloads.get(name) or {}).get("response") or {}).get("data") or {}
    if isinstance(data, list):
        return list(data)
    return list(data.get("data") or [])


def _season_quality_from_episodes(series, plex_for_show, episode_cache) -> Dict[str, Dict[str, Any]]:
    """Build per-season codec, resolution, quality, and H.264 totals from Sonarr episode metadata."""
    season_quality: Dict[str, Dict[str, Any]] = {}
    ep_cache = episode_cache or {}
    for show in series:
        show_media = plex_for_show.get(int(show["id"])) or {}
        fallback_res = model.resolution_label(show_media.get("video_resolution"))
        fallback_codec = str(show_media.get("video_codec") or "").upper()
        by_season: Dict[int, List[Dict[str, Any]]] = {}
        for fm in (ep_cache.get(str(show["id"])) or {}).get("file_meta") or []:
            snum = int(fm.get("season") or 0)
            if snum > 0:
                by_season.setdefault(snum, []).append(fm)
        for season in show.get("seasons") or []:
            number = int(season.get("seasonNumber") or 0)
            if not number:
                continue
            items = by_season.get(number) or []
            if not items:
                season_quality["season-%s-%s" % (show["id"], number)] = {
                    "quality": ("WEB-DL %s" % fallback_res) if fallback_res else "",
                    "codec": fallback_codec,
                    "resolution": fallback_res,
                }
                continue
            codec_bytes: Dict[str, int] = {}
            codec_raw: Dict[str, str] = {}
            res_bytes: Dict[str, int] = {}
            qual_bytes: Dict[str, int] = {}
            h264_bytes = 0
            h264_runtime = 0
            h264_eps = 0
            for fm in items:
                size = max(int(fm.get("bytes") or 0), 1)
                raw_c = str(fm.get("codec") or "").strip()
                fam = model.codec_family(raw_c) if raw_c else "Unknown"
                if fam != "Unknown":
                    codec_bytes[fam] = codec_bytes.get(fam, 0) + size
                    codec_raw.setdefault(fam, raw_c.upper())
                if fam == "H.264":
                    h264_bytes += int(fm.get("bytes") or 0)
                    h264_eps += 1
                    h264_runtime += model.oversized_runtime_min(
                        fm.get("runtime"), fm.get("episode_runtime"))
                r = model.resolution_label(fm.get("resolution"))
                if r:
                    res_bytes[r] = res_bytes.get(r, 0) + size
                q = str(fm.get("quality") or "").strip()
                if q:
                    qual_bytes[q] = qual_bytes.get(q, 0) + size
            dominant_fam = max(codec_bytes, key=codec_bytes.get) if codec_bytes else ""
            codec = codec_raw.get(dominant_fam, "") if dominant_fam else fallback_codec
            res = max(res_bytes, key=res_bytes.get) if res_bytes else fallback_res
            quality = max(qual_bytes, key=qual_bytes.get) if qual_bytes else (("WEB-DL %s" % res) if res else "")
            entry: Dict[str, Any] = {
                "quality": quality,
                "codec": codec,
                "resolution": res,
            }
            if h264_eps > 0:
                entry.update({
                    "h264_bytes": h264_bytes,
                    "h264_runtime_min": h264_runtime,
                    "h264_episodes": h264_eps,
                    "total_episodes": len(items),
                })
            season_quality["season-%s-%s" % (show["id"], number)] = entry
    return season_quality


def _assemble(cfg, store, tautulli, movies, series, movies_media, shows_media,
              users, libraries, history_done, torrents=None, torrent_rows=None,
              plex_items=None, plex_sections=None, episode_cache=None):
    mappings = cfg.library_path_map
    history = store.history_rows()
    budget = {"left": cfg.library_metadata_budget}
    movie_by_id = match._index_ids(movies, {"tmdb": "tmdbId", "imdb": "imdbId"})
    movie_by_path = match.movie_paths(movies)
    show_by_id = match._index_ids(series, {"tvdb": "tvdbId", "imdb": "imdbId", "tmdb": "tmdbId"})
    show_by_path = match.show_paths(series)

    plex_for_movie = {}
    plex_for_show = {}
    if plex_items:
        _link_managers(movies, series, plex_items, movies_media, shows_media, mappings,
                       plex_for_movie, plex_for_show, tvfiles.tv_roots(plex_sections, series))
    else:
        for row in movies_media:
            hit, thumb = _match_row(store, tautulli, row, "movie", movies, movie_by_id,
                                    movie_by_path, mappings, budget, cfg)
            if hit is None:
                continue
            plex_for_movie[int(hit["id"])] = row
            hit["_plex_key"] = str(row.get("rating_key") or "")
            hit["_thumb"] = thumb or _plex_thumb(row)
        for row in shows_media:
            hit, thumb = _match_row(store, tautulli, row, "show", series, show_by_id,
                                    show_by_path, mappings, budget, cfg)
            if hit is None:
                continue
            plex_for_show[int(hit["id"])] = row
            hit["_plex_key"] = str(row.get("rating_key") or "")
            hit["_thumb"] = thumb or _plex_thumb(row)
    for movie in movies:
        movie["radarrHasFile"] = _movie_file_ok(movie)
    _adopt_plex_files(movies, plex_for_movie)

    movie_title = {}
    for movie in movies:
        plex = plex_for_movie.get(int(movie["id"]))
        if plex:
            movie_title[str(plex.get("rating_key"))] = (movie.get("title"), movie.get("year"))
    show_title = {}
    for show in series:
        plex = plex_for_show.get(int(show["id"]))
        if plex:
            show_title[str(plex.get("rating_key"))] = show.get("title")

    aligned_movies = []
    for row in movies_media:
        item = dict(row)
        mapped = movie_title.get(str(row.get("rating_key")))
        if mapped:
            item["title"], item["year"] = mapped[0], mapped[1]
        aligned_movies.append(item)
    aligned_shows = []
    for row in shows_media:
        item = dict(row)
        mapped = show_title.get(str(row.get("rating_key")))
        if mapped:
            item["title"] = mapped
        aligned_shows.append(item)
    aligned_history = []
    for row in history:
        item = dict(row)
        if item.get("media_type") == "movie":
            mapped = movie_title.get(str(item.get("rating_key")))
            if mapped:
                item["title"], item["year"] = mapped[0], mapped[1]
        elif item.get("media_type") == "episode":
            mapped = show_title.get(str(item.get("grandparent_rating_key")))
            if mapped:
                item["grandparent_title"] = mapped
        aligned_history.append(item)

    season_quality = _season_quality_from_episodes(series, plex_for_show, episode_cache)

    if torrents is None or torrent_rows is None:
        torrents, torrent_rows = _torrent_flags(cfg, movies, series, store)
    quota = _quota(store, movies, series)
    payloads_tv = _tv_inventory(plex_sections, series, plex_items, mappings)
    payloads = {
        "radarr_movies.json": movies,
        "sonarr_series.json": series,
        "get_library_media_info_movies.json": _wrap(aligned_movies),
        "get_library_media_info_shows.json": _wrap(aligned_shows),
        "get_library_media_info_seasons.json": _wrap(_season_media_rows(plex_items, plex_for_show, series)),
        "get_history.json": _wrap(aligned_history),
        "get_users_table.json": _wrap(users),
        "get_libraries.json": {"response": {"result": "success", "data": libraries}},
        "torrents.json": torrents,
        "_torrents": torrent_rows,
        "preview_flags.json": {"kept": [], "no_poster": [], "season_quality": season_quality,
                               "history_incomplete": False},
        "quota.json": quota,
        "reclaim_report.json": {
            "leftovers": {"enabled": False, "error": None, "items": [], "torrents": 0},
            "junk": [], "files": [], "duplicates": [],
        },
        "directories.json": {"ts": int(time.time()), "total": 0, "root_path": "",
                             "root": {"bytes": 0, "children": {}}},
        "plex_movies.json": _untracked_movies(movies, plex_items, plex_for_movie, plex_sections, mappings),
        "plex_catalog.json": fixes.catalog_rows(plex_items),
        "tv_files.json": payloads_tv,
        "movie_copies.json": _with_tv_copies(
            _movie_copies(movies, plex_items, mappings),
            payloads_tv),
        "season_overrides.json": _season_overrides(cfg),
        "plex_watch.json": _plex_watch_payload(plex_items),
        "episodes.json": _episode_rows(series, plex_items, plex_for_show),
        "look.json": _look_payload(cfg, plex_sections, torrent_rows),
    }
    space_view = _space_breakdown(
        cfg, movies, series, plex_sections, payloads["plex_movies.json"], int(quota.get("used") or 0))
    payloads["space.json"] = space_view
    quota.update(space_view.get("quota") or {})
    payloads["quota.json"] = quota
    payloads["category_events.json"] = _category_events(
        movies, series, payloads["plex_movies.json"], space_view, int(quota.get("junk_bytes") or 0))
    return payloads, movies, series


def _copy_plex_fields(previous, current) -> None:
    old = {match.norm_path(row.get("path") or ""): row for row in (previous or {}).get("file_meta") or []}
    for row in (current or {}).get("file_meta") or []:
        prior = old.get(match.norm_path(row.get("path") or "")) or {}
        for key in ("plex_duration", "width", "height"):
            if prior.get(key) and not row.get(key):
                row[key] = prior.get(key)


def _attach_plex_file_meta(cache, plex_items, mappings) -> Dict:
    """Copy Plex duration and picture size onto cached episode files. No service calls."""
    if not cache or not plex_items:
        return cache
    by_path = {}
    for item in plex_items.values():
        if item.get("metadata_type") not in (1, "1", 4, "4"):
            continue
        for path in item.get("files") or []:
            rewritten = match.norm_path(match.rewrite_path(path, mappings))
            if rewritten:
                by_path[rewritten] = item
    for item in cache.values():
        for row in (item or {}).get("file_meta") or []:
            plex = by_path.get(match.norm_path(row.get("path") or ""))
            if not plex:
                continue
            if plex.get("duration"):
                row["plex_duration"] = plex.get("duration")
            if plex.get("width"):
                row["width"] = plex.get("width")
            if plex.get("height"):
                row["height"] = plex.get("height")
    return cache


def _sonarr_files_from_cache(cache) -> List[Dict[str, Any]]:
    rows = []
    for sid, item in (cache or {}).items():
        for path in (item or {}).get("files") or []:
            if path:
                rows.append({"series_id": int(sid), "path": match.norm_path(path)})
    return rows


def _link_managers(movies, series, plex_items, movies_media, shows_media, mappings,
                  plex_for_movie, plex_for_show, tv_roots=None):
    """Link each Radarr movie and Sonarr show to one Plex item.

    External ids from tag_type 314 win, then file paths, then a unique title
    and year. Tautulli rows only supply the thumb and play counts.
    """
    media_by_key = {}
    for row in list(movies_media or []) + list(shows_media or []):
        key = str(row.get("rating_key") or "")
        if key:
            media_by_key[key] = row
    movie_rows = _catalog(plex_items, 1)
    show_rows = _catalog(plex_items, 2)
    _link_kind(movies, movie_rows, "movie", mappings, media_by_key, plex_for_movie,
               {"tmdb": "tmdbId", "imdb": "imdbId"})
    _link_kind(series, show_rows, "show", mappings, media_by_key, plex_for_show,
               {"tvdb": "tvdbId", "imdb": "imdbId", "tmdb": "tmdbId"}, tv_roots)


def _catalog(plex_items, metadata_type: int) -> List[Dict]:
    rows = []
    for item in (plex_items or {}).values():
        if item.get("metadata_type") not in (metadata_type, str(metadata_type)):
            continue
        rows.append({
            "rating_key": str(item.get("rating_key") or ""),
            "title": item.get("title") or "",
            "year": item.get("year"),
            "guids": list(item.get("guids") or []),
            "guid": item.get("guid") or "",
            "files": list(item.get("files") or []),
            "file": (item.get("files") or [""])[0],
            "added_at": item.get("added_at"),
            "file_added": item.get("file_added"),
            "size": item.get("size") or 0,
            "library_section_id": item.get("library_section_id"),
            "thumb": "",
        })
    return rows


def _link_kind(managers, plex_rows, kind, mappings, media_by_key, bucket, fields, tv_roots=None):
    by_guid = {}
    by_path = {}
    roots = [match.norm_path(root) for root in (tv_roots or []) if root]
    for row in plex_rows:
        for guid_kind, ident in match.guids_from_metadata(row).items():
            by_guid.setdefault((guid_kind, ident), []).append(row)
        for path in _row_paths(row):
            rewritten = match.rewrite_path(path, mappings)
            by_path.setdefault(rewritten, row)
            parent = os.path.dirname(rewritten)
            if kind == "show":
                folder = tvfiles.show_folder(rewritten, roots) if roots else parent
                if folder and folder not in roots:
                    by_path.setdefault(folder, row)
                elif parent and parent not in roots:
                    by_path.setdefault(parent, row)
            else:
                by_path.setdefault(parent, row)
    taken = set()
    for manager in managers:
        hit = _manager_plex_hit(manager, plex_rows, by_guid, by_path, mappings, kind, fields, taken)
        if hit is None:
            continue
        taken.add(hit["rating_key"])
        media = media_by_key.get(hit["rating_key"]) or {}
        row = dict(hit)
        for key in ("thumb", "last_played", "play_count", "video_resolution", "video_codec"):
            if media.get(key) not in (None, ""):
                row[key] = media.get(key)
        bucket[int(manager["id"])] = row
        manager["_plex_key"] = hit["rating_key"]
        manager["_thumb"] = row.get("thumb") or _plex_thumb(row)


def _manager_plex_hit(manager, plex_rows, by_guid, by_path, mappings, kind, fields, taken):
    paths = match.movie_paths([manager]) if kind == "movie" else match.show_paths([manager])
    rewritten_paths = {match.rewrite_path(path, mappings) for path in paths if path}
    rewritten_dirs = {os.path.dirname(p) for p in rewritten_paths if p}
    for guid_kind, field in fields.items():
        value = manager.get(field)
        if value in (None, "", 0, "0"):
            continue
        ident = str(value)
        if guid_kind == "imdb" and not ident.startswith("tt"):
            ident = "tt" + ident
        if guid_kind == "imdb":
            ident = ident.lower()
        choices = [row for row in by_guid.get((guid_kind, ident), []) if row["rating_key"] not in taken]
        if len(choices) == 1:
            return choices[0]
        if len(choices) > 1:
            for choice in choices:
                c_paths = {match.rewrite_path(p, mappings) for p in _row_paths(choice) if p}
                if (c_paths & rewritten_paths) or ({os.path.dirname(p) for p in c_paths} & rewritten_dirs):
                    return choice
            return choices[0]
    for path in paths:
        rewritten = match.rewrite_path(path, mappings)
        row = by_path.get(rewritten) or by_path.get(os.path.dirname(rewritten))
        if row is not None and row["rating_key"] not in taken:
            return row
    available = [r for r in plex_rows if r["rating_key"] not in taken]
    title_hit, ambiguous = match.match_title_year(manager.get("title") or "", manager.get("year"), available)
    if title_hit is not None and not ambiguous:
        return title_hit
    return None


def _collection_title(movie: Dict) -> str:
    collection = movie.get("collection") or {}
    if isinstance(collection, dict):
        return str(collection.get("title") or collection.get("name") or "").strip()
    return str(collection or "").strip()


def _reuse_collections(movies: List[Dict], previous: List[Dict]) -> None:
    known = {int(movie["id"]): movie.get("collection") for movie in previous if movie.get("id") is not None}
    for movie in movies:
        if _collection_title(movie):
            continue
        stored = known.get(int(movie["id"]))
        if stored:
            movie["collection"] = stored


def _fill_collections(radarr: Radarr, movies: List[Dict]) -> None:
    """Use collection data already on each movie. One extra Radarr call only if none have it."""
    if any(_collection_title(movie) for movie in movies):
        return
    try:
        collections = radarr.collections()
    except ServiceError:
        return
    by_tmdb = {}
    for collection in collections:
        title = str(collection.get("title") or "").strip()
        if not title:
            continue
        for item in collection.get("movies") or []:
            tmdb = item.get("tmdbId") if isinstance(item, dict) else item
            if tmdb not in (None, "", 0, "0"):
                by_tmdb[str(tmdb)] = title
    for movie in movies:
        title = by_tmdb.get(str(movie.get("tmdbId") or ""))
        if title:
            movie["collection"] = {"title": title, "tmdbId": movie.get("collection", {}).get("tmdbId")
                                   if isinstance(movie.get("collection"), dict) else None}


def _episode_rows(series, plex_items, plex_for_show) -> List[Dict]:
    """Episode sizes from the local Plex library. No extra Sonarr calls."""
    if not plex_items:
        return []
    show_key = {}
    for show in series:
        plex = plex_for_show.get(int(show["id"])) or {}
        key = str(plex.get("rating_key") or "")
        if key:
            show_key[key] = int(show["id"])
    seasons = {}
    for item in plex_items.values():
        if item.get("metadata_type") in (3, "3"):
            seasons[str(item.get("rating_key"))] = item
    rows = []
    for item in plex_items.values():
        if item.get("metadata_type") not in (4, "4"):
            continue
        season = seasons.get(str(item.get("parent_id") or ""))
        if not season:
            continue
        show_id = show_key.get(str(season.get("parent_id") or ""))
        if not show_id:
            continue
        number = season.get("index") or 0
        episode = item.get("index") or 0
        try:
            number = int(number)
            episode = int(episode)
        except (TypeError, ValueError):
            continue
        if number < 0 or episode <= 0:
            continue
        rows.append({
            "id": "episode-%s-%s-%s" % (show_id, number, episode),
            "show_id": show_id,
            "season": number,
            "episode": episode,
            "title": item.get("title") or ("Episode %d" % episode),
            "bytes": _disk_or_reported(item),
        })
    # One row per episode. A second Plex item for the same episode would
    # otherwise make the chart season larger than Reclaim.
    unique = {}
    for row in rows:
        key = (row["show_id"], row["season"], row["episode"])
        previous = unique.get(key)
        if previous is None or row["bytes"] > previous["bytes"]:
            unique[key] = row
    rows = list(unique.values())
    rows.sort(key=lambda row: (row["show_id"], row["season"], row["episode"]))
    return rows


def _tv_inventory(plex_sections, series, plex_items, mappings) -> Dict[str, Any]:
    roots = tvfiles.tv_roots(plex_sections, series)
    shows = tvfiles.plex_show_rows(plex_items, mappings)
    return tvfiles.walk(roots, series, shows, mappings)


def _with_tv_copies(copies, inventory) -> List[Dict]:
    rows = list(copies or [])
    seen = {match.norm_path(path) for row in rows for path in (row.get("files") or [])}
    for row in (inventory or {}).get("duplicates") or []:
        path = match.norm_path(row.get("path") or "")
        if path and path not in seen:
            rows.append(row)
            seen.add(path)
    return rows


def _look_payload(cfg, plex_sections, torrent_rows=None) -> Dict[str, Any]:
    roots = []
    movie_roots = []
    tv_roots = []
    for section in plex_sections or []:
        if _section_kind(section) == "music":
            roots.extend(section.get("roots") or [])
        if _section_kind(section) == "movies":
            movie_roots.extend(section.get("roots") or [])
        if _section_kind(section) == "tv":
            tv_roots.extend(section.get("roots") or [])
    music = _music_artists(roots)
    incomplete = _incomplete_files(cfg, torrent_rows, movie_roots, tv_roots)
    return {"incomplete": incomplete, "music": music}


def _music_artists(roots: List[str]) -> Dict[str, Any]:
    artists = []
    files = 0
    total = 0
    audio = (".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".alac")
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            folder = os.path.join(root, name)
            if not os.path.isdir(folder) or os.path.islink(folder):
                continue
            artist_bytes = 0
            artist_files = 0
            albums = {}
            for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
                dirnames[:] = [child for child in dirnames if not os.path.islink(os.path.join(dirpath, child))]
                relative = os.path.relpath(dirpath, folder)
                album = name if relative in (".", "") else relative.split(os.sep)[0]
                for filename in filenames:
                    if not filename.lower().endswith(audio):
                        continue
                    full = os.path.join(dirpath, filename)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        continue
                    artist_bytes += size
                    artist_files += 1
                    bucket = albums.setdefault(album, {"name": album, "bytes": 0, "files": 0})
                    bucket["bytes"] += size
                    bucket["files"] += 1
            if artist_files:
                album_rows = sorted(albums.values(), key=lambda row: -row["bytes"])
                artists.append({"name": name, "bytes": artist_bytes, "files": artist_files,
                                "albums": album_rows})
                files += artist_files
                total += artist_bytes
    artists.sort(key=lambda row: -row["bytes"])
    return {"bytes": total, "files": files, "artists": artists}


def _incomplete_files(cfg, torrent_rows=None, movie_roots=None, tv_roots=None) -> List[Dict]:
    roots = []
    scan = os.path.expanduser(cfg.scan_path or "")
    for root in (list(space.download_roots(scan)) + list(movie_roots or [])
                 + list(tv_roots or []) + ([scan] if scan else [])):
        if root and os.path.isdir(root):
            real_root = os.path.realpath(root)
            if real_root not in roots:
                roots.append(real_root)
    roots = _prune_nested_paths(roots)
    movie_roots = [os.path.realpath(path) for path in (movie_roots or []) if path]
    active = _claimed_download_paths(torrent_rows)
    found = []
    seen = set()
    suffixes = (".part", ".cyberducksegment")

    def add_partial(full, name, size):
        in_movies = any(full == base or full.startswith((base if base == os.sep else base + os.sep)) for base in movie_roots)
        # A finished torrent can still name an old .part in the Movies folder.
        if full in seen or (_path_claimed(full, active) and not in_movies):
            return
        if size < 10 * 1024 * 1024:
            return
        seen.add(full)
        found.append({
            "id": "partial-%d" % (len(found) + 1),
            "name": name,
            "path": full,
            "bytes": size,
        })

    for root in roots:
        try:
            root_dev = os.lstat(root).st_dev
        except OSError:
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            keep = []
            for name in dirnames:
                full_dir = os.path.join(dirpath, name)
                if name.startswith(".") or os.path.islink(full_dir):
                    continue
                try:
                    if os.lstat(full_dir).st_dev != root_dev:
                        continue
                except OSError:
                    continue
                if name.lower().endswith(".cyberducksegment"):
                    size = 0
                    for walk_dir, _walk_names, walk_files in os.walk(full_dir, followlinks=False):
                        for filename in walk_files:
                            try:
                                size += os.path.getsize(os.path.join(walk_dir, filename))
                            except OSError:
                                continue
                    add_partial(os.path.realpath(full_dir), name, size)
                    continue
                keep.append(name)
            dirnames[:] = keep
            for name in filenames:
                lower = name.lower()
                if not lower.endswith(suffixes):
                    continue
                full = os.path.realpath(os.path.join(dirpath, name))
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                add_partial(full, name, size)
    found.sort(key=lambda row: -row["bytes"])
    for index, row in enumerate(found, 1):
        row["id"] = "partial-%d" % index
    return found


def _claimed_download_paths(torrent_rows) -> List[str]:
    """Paths owned by torrents already read during this sync. No extra RPC."""
    paths = []
    for torrent in torrent_rows or []:
        for path in torrent.get("paths") or []:
            if path:
                paths.append(match.norm_path(path))
                paths.append(match.norm_path(path) + ".part")
    return paths


def _active_download_paths(cfg) -> List[str]:
    """Used at delete time, when the stored torrent list may be stale."""
    client = _torrent_client(cfg)
    if client is None:
        return []
    try:
        rows = transmission.list_torrents(client)
    except transmission.TransmissionError:
        return []
    return _claimed_download_paths(rows)


def _path_claimed(path: str, claimed: List[str]) -> bool:
    target = match.norm_path(path)
    for other in claimed:
        if not other:
            continue
        if target == other or target.startswith(other + os.sep) or other.startswith(target + os.sep):
            return True
    return False


def _section_kind(section: Dict) -> str:
    name = str(section.get("name") or "").strip().lower()
    kind = section.get("section_type")
    if any(word in name for word in ("sport", "doc", "audiobook", "audio book")):
        return "other"
    if kind in (1, "1"):
        return "movies"
    if kind in (2, "2"):
        return "tv"
    if kind in (8, "8"):
        return "music"
    return "other"


def _years_close(left, right) -> bool:
    if left in (None, "", 0, "0") or right in (None, "", 0, "0"):
        return True
    try:
        return abs(int(left) - int(right)) <= 1
    except (TypeError, ValueError):
        return str(left) == str(right)


def _disk_or_reported(item) -> int:
    files = list(item.get("files") or [])
    sized = localdb.existing_bytes(files)
    if sized is not None:
        return sized
    return int(item.get("size") or 0)


def _season_disk_size(item, kids) -> int:
    files = []
    for kid in kids or []:
        files.extend(kid.get("files") or [])
    if not files:
        files = list(item.get("files") or [])
    sized = localdb.existing_bytes(files)
    if sized is not None:
        return sized
    return int(item.get("size") or 0) or sum(int(kid.get("size") or 0) for kid in kids)


def _season_media_rows(plex_items, plex_for_show, series) -> List[Dict[str, Any]]:
    """Season size and duration from Plex, for shows Sonarr has no files for."""
    if not plex_items:
        return []
    show_key = {}
    for show in series or []:
        plex = (plex_for_show or {}).get(int(show["id"])) or {}
        key = str(plex.get("rating_key") or show.get("_plex_key") or "")
        if key:
            show_key[key] = show
    episodes = {}
    for item in plex_items.values():
        if item.get("metadata_type") not in (4, "4", "episode"):
            continue
        parent = str(item.get("parent_id") or "")
        episodes.setdefault(parent, []).append(item)
    rows = []
    for item in plex_items.values():
        if item.get("metadata_type") not in (3, "3", "season"):
            continue
        parent = str(item.get("parent_id") or "")
        kids = episodes.get(str(item.get("rating_key") or ""), [])
        size = _season_disk_size(item, kids)
        duration = localdb.item_duration(item.get("duration")) or sum(
            localdb.item_duration(kid.get("duration")) for kid in kids)
        if size <= 0 and duration <= 0:
            continue
        rows.append({
            "rating_key": str(item.get("rating_key") or ""),
            "parent_rating_key": parent,
            "title": item.get("title") or "",
            "media_index": item.get("index") or "",
            "file_size": size,
            "episode_count": len(kids),
            "duration": duration,
            "video_resolution": "",
            "video_codec": "",
        })
    return rows


def _plex_watch_payload(plex_items) -> Dict[str, Any]:
    """Compact Plex watch counts, guids and duplicate rating keys for the view model."""
    items = {}
    seasons = {}
    guids = {}
    groups = {}
    title_groups = {}
    for key, item in (plex_items or {}).items():
        kind = item.get("metadata_type")
        if kind not in (1, 2, "1", "2"):
            continue
        watch = item.get("watch") or {}
        if watch.get("view_count") or watch.get("view_rows") or watch.get("last_viewed_at"):
            items[str(key)] = {
                "view_count": int(watch.get("view_count") or 0),
                "view_rows": int(watch.get("view_rows") or 0),
                "last_viewed_at": watch.get("last_viewed_at"),
                "partial": bool(watch.get("partial")),
                "accounts": list(watch.get("accounts") or []),
                "title": item.get("title") or "",
                "year": item.get("year"),
                "guids": list(item.get("guids") or []),
            }
        for number, season in (item.get("season_watch") or {}).items():
            if season.get("view_count") or season.get("view_rows") or season.get("last_viewed_at"):
                seasons["%s|%s" % (key, number)] = {
                    "view_count": int(season.get("view_count") or 0),
                    "view_rows": int(season.get("view_rows") or 0),
                    "last_viewed_at": season.get("last_viewed_at"),
                    "partial": bool(season.get("partial")),
                }
        tokens = []
        raw_guid = str(item.get("guid") or "")
        if raw_guid:
            tokens.append(raw_guid)
            groups.setdefault(raw_guid.lower(), set()).add(str(key))
        for guid in item.get("guids") or []:
            if guid and guid not in tokens:
                tokens.append(guid)
            kind_name = str(guid).split("://", 1)[0]
            if kind_name in ("imdb", "tmdb", "tvdb"):
                groups.setdefault(str(guid).lower(), set()).add(str(key))
        if tokens:
            guids[str(key)] = tokens
        title = match.norm_title(item.get("title") or "")
        if title:
            title_groups.setdefault((str(kind), title), []).append((str(key), item.get("year")))
    aliases = {}
    for keys in groups.values():
        if len(keys) < 2:
            continue
        for key in keys:
            aliases.setdefault(key, set()).update(keys)
    for copies in title_groups.values():
        for index, (key, year) in enumerate(copies):
            if year in (None, "", 0, "0"):
                continue
            for other, other_year in copies[index + 1:]:
                if other_year in (None, "", 0, "0"):
                    continue
                if not _years_close(year, other_year):
                    continue
                aliases.setdefault(key, set()).update((key, other))
                aliases.setdefault(other, set()).update((key, other))
    changed = True
    while changed:
        changed = False
        for key, values in list(aliases.items()):
            merged = set(values)
            for other in list(values):
                merged.update(aliases.get(other) or ())
            if merged != values:
                aliases[key] = merged
                changed = True
    return {
        "items": items,
        "seasons": seasons,
        "guids": guids,
        "aliases": {key: sorted(values) for key, values in aliases.items()},
    }


def _movie_year(title: Any, year: Any) -> int:
    """Use the stored year, or a trailing (YYYY) on the title when the year is missing."""
    try:
        value = int(year or 0)
    except (TypeError, ValueError):
        value = 0
    if value:
        return value
    text = str(title or "").strip()
    if len(text) >= 6 and text.endswith(")") and text[-6] == "(" and text[-5:-1].isdigit():
        parsed = int(text[-5:-1])
        if 1900 <= parsed <= 2100:
            return parsed
    return 0


def _movie_identity(movie: Dict) -> set:
    ids = set()
    if movie.get("tmdbId") not in (None, "", 0, "0"):
        ids.add("tmdb:" + str(movie.get("tmdbId")))
    imdb = str(movie.get("imdbId") or "").lower()
    if imdb:
        ids.add("imdb:" + (imdb if imdb.startswith("tt") else "tt" + imdb))
    path = match.norm_path(movie.get("path") or "")
    if path:
        ids.add("path:" + path)
    file_path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
    if file_path:
        ids.add("path:" + file_path)
    return ids


def _plex_identity(item: Dict, mappings) -> set:
    ids = set()
    for kind, ident in match.guids_from_metadata(item).items():
        ids.add("%s:%s" % (kind, ident))
    for path in item.get("files") or []:
        rewritten = match.rewrite_path(path, mappings)
        ids.add("path:" + match.norm_path(rewritten))
    return ids


def _movie_file_ok(movie: Dict) -> bool:
    info = movie.get("movieFile") or {}
    path = str(info.get("path") or "")
    size = int(info.get("size") or movie.get("sizeOnDisk") or 0)
    if not path and not movie.get("hasFile"):
        return False
    if size <= 0 and not path:
        return False
    if path and os.path.isabs(path) and not localdb.file_present(path):
        return False
    return bool(path or size > 0)


def _adopt_plex_files(movies, plex_for_movie) -> None:
    """When Radarr has no usable file, the Plex file on disk is the movie's file."""
    for movie in movies or []:
        if _movie_file_ok(movie):
            continue
        plex = (plex_for_movie or {}).get(int(movie["id"])) or {}
        files = localdb.present_files(
            [path for path in (plex.get("files") or []) if path and localdb.file_present(path)])
        if not files:
            continue
        size = localdb.existing_bytes(files)
        if size is None:
            size = int(plex.get("size") or 0)
        if size <= 0:
            try:
                size = os.path.getsize(files[0])
            except OSError:
                size = 0
        if size <= 0:
            continue
        movie["hasFile"] = True
        movie["sizeOnDisk"] = size
        movie["movieFile"] = {"path": files[0], "size": size}
        movie["_from_plex_file"] = True


def _file_token(prefix: str, path: str) -> str:
    digest = hashlib.sha1(match.norm_path(path).encode("utf-8", "replace")).hexdigest()[:16]
    return "%s-%s" % (prefix, digest)


def _index_radarr_movies(movies):
    by_id = {}
    by_folder_title = {}
    for movie in movies or []:
        for token in _movie_identity(movie):
            by_id.setdefault(token, []).append(movie)
        folder = match.norm_path(movie.get("path") or "")
        title = match.norm_title(movie.get("title") or "")
        if folder and title:
            by_folder_title.setdefault((folder, title), []).append(movie)
    return by_id, by_folder_title


def _lookup_radarr_matches(by_id, by_folder_title, item, mappings) -> List[Dict]:
    hits = []
    seen_ids = set()
    for token in _plex_identity(item, mappings):
        for movie in by_id.get(token, ()):
            mid = id(movie)
            if mid not in seen_ids:
                seen_ids.add(mid)
                hits.append(movie)
    title = match.norm_title(item.get("title") or "")
    if title:
        for path in item.get("files") or []:
            if not path:
                continue
            folder = match.norm_path(os.path.dirname(match.rewrite_path(path, mappings)))
            for movie in by_folder_title.get((folder, title), ()):
                mid = id(movie)
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    hits.append(movie)
    return hits


def _radarr_matches(movies, item, mappings) -> List[Dict]:
    """Radarr movies that are the same film as this Plex item."""
    by_id, by_folder_title = _index_radarr_movies(movies)
    return _lookup_radarr_matches(by_id, by_folder_title, item, mappings)


def _untracked_movies(movies, plex_items, plex_for_movie, plex_sections, mappings=None) -> List[Dict]:
    linked = {}
    for movie in movies or []:
        plex = (plex_for_movie or {}).get(int(movie["id"])) or {}
        key = str(plex.get("rating_key") or "")
        if key:
            linked[key] = movie
    by_id, by_folder_title = _index_radarr_movies(movies)
    movie_sections = {
        str(section.get("id"))
        for section in (plex_sections or [])
        if _section_kind(section) == "movies"
    }
    rows = []
    for item in (plex_items or {}).values():
        if item.get("metadata_type") not in (1, "1"):
            continue
        key = str(item.get("rating_key") or "")
        if not key:
            continue
        # A Radarr match hides the Plex row only when Radarr already has a file.
        # A match with no file, or a different copy, still leaves this file to chart.
        candidates = [linked[key]] if key in linked else _lookup_radarr_matches(by_id, by_folder_title, item, mappings)
        if any(_movie_file_ok(movie) for movie in candidates):
            continue
        section = str(item.get("library_section_id") or "")
        if movie_sections and section and section not in movie_sections:
            continue
        files = localdb.present_files(list(item.get("files") or []))
        size = localdb.existing_bytes(files)
        if size is None:
            size = int(item.get("size") or 0)
        if not files or size <= 0:
            continue
        rows.append({
            "id": "plex-%s" % key,
            "rating_key": key,
            "title": item.get("title") or "Untitled",
            "year": _movie_year(item.get("title"), item.get("year")),
            "bytes": size,
            "added_at": item.get("added_at"),
            "path": os.path.dirname(files[0]) if files else "",
            "files": files,
            "section_id": section,
            "thumb": "/library/metadata/%s/thumb" % key,
            "guids": list(item.get("guids") or []),
        })
    return rows


VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg")
EXTRA_WORDS = ("/extras/", "/featurettes/", "/behind the scenes/")
_EXTRA_DIRS = frozenset({"extras", "featurettes", "behind the scenes", "sample", "samples", "trailer", "trailers"})
_EXTRA_STEM_RE = re.compile(r"(?:^|[\s._\-\[\(])(sample|trailer)$", re.I)


def _is_extra_path(path: str) -> bool:
    lower = path.lower().replace("\\", "/")
    if any(word in lower for word in EXTRA_WORDS):
        return True
    parts = [part for part in lower.split("/") if part]
    if any(part in _EXTRA_DIRS for part in parts[:-1]):
        return True
    stem = os.path.splitext(parts[-1])[0] if parts else ""
    return bool(_EXTRA_STEM_RE.search(stem))


def _accounted_movie_paths(movies, plex_items, mappings) -> set:
    paths = set()
    for movie in movies or []:
        path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if path:
            paths.add(path)
    for item in (plex_items or {}).values():
        if item.get("metadata_type") not in (1, "1"):
            continue
        for path in item.get("files") or []:
            paths.add(match.norm_path(match.rewrite_path(path, mappings)))
    return paths


def _movie_copies(movies, plex_items, mappings) -> List[Dict]:
    """Second files of a film Radarr already charts under another path."""
    copies = []
    seen = set()
    by_id, by_folder_title = _index_radarr_movies(movies)
    for movie in movies or []:
        path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if path and _movie_file_ok(movie):
            seen.add(path)
    for item in (plex_items or {}).values():
        if item.get("metadata_type") not in (1, "1"):
            continue
        primary = ""
        title = item.get("title") or "Film"
        for movie in _lookup_radarr_matches(by_id, by_folder_title, item, mappings):
            path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
            if path and _movie_file_ok(movie):
                primary = path
                title = movie.get("title") or title
                break
        if not primary:
            continue
        files = [match.norm_path(match.rewrite_path(path, mappings))
                 for path in (item.get("files") or []) if path]
        for path in files:
            if path == primary or path in seen:
                continue
            seen.add(path)
            try:
                size = os.path.getsize(path) if os.path.isfile(path) else 0
            except OSError:
                size = 0
            if size <= 0:
                continue
            copies.append({
                "id": _file_token("copy", path),
                "title": title,
                "path": path,
                "bytes": size,
                "files": [path],
                "kind": "copy",
                "kept_path": primary,
                "kept_label": os.path.basename(primary) or title,
            })
    return copies


def _with_tv_files(payloads: Dict[str, Any]) -> Dict[str, Any]:
    """Refresh the TV disk walk so sizes follow files that exist now."""
    inventory = payloads.get("tv_files.json") or {}
    roots = inventory.get("roots") or []
    if not roots:
        return payloads
    prior_plex_paths = {match.norm_path(p) for p in (inventory.get("plex_paths") or []) if p}
    series = payloads.get("sonarr_series.json") or []
    shows = []
    for row in inventory.get("shows") or []:
        if row.get("rating_key") or row.get("in_plex"):
            row_paths = [item.get("path") for item in row.get("files") or [] if item.get("path")]
            plex_files = [p for p in row_paths if match.norm_path(p) in prior_plex_paths] if prior_plex_paths else row_paths
            shows.append({
                "rating_key": row.get("rating_key") or "",
                "title": row.get("title") or "",
                "year": row.get("year") or 0,
                "files": plex_files,
                "path": row.get("folder") or "",
                "guids": list(row.get("guids") or []),
                "guid": row.get("guid") or "",
                "section_id": str(row.get("section_id") or ""),
            })
    walked = tvfiles.walk(roots, series, shows, None)
    if prior_plex_paths:
        walked["plex_paths"] = sorted(prior_plex_paths)
    payloads["tv_files.json"] = walked
    payloads["movie_copies.json"] = _with_tv_copies(payloads.get("movie_copies.json"), payloads["tv_files.json"])
    return payloads


def _with_disk_movies(cfg, store, payloads: Dict[str, Any]) -> Dict[str, Any]:
    if cfg is None or store is None:
        return payloads
    space_view = payloads.get("space.json") or {}
    roots = ((space_view.get("roots") or {}).get("movies") or [])
    found = disk_movie_rows(
        cfg, store, payloads.get("radarr_movies.json") or [],
        {}, cfg.library_path_map, roots)
    # Plex paths already stored on untracked rows count as accounted.
    known = set()
    for row in payloads.get("plex_movies.json") or []:
        for path in row.get("files") or []:
            known.add(match.norm_path(path))
    for movie in payloads.get("radarr_movies.json") or []:
        path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if path:
            known.add(path)
    copies = list(payloads.get("movie_copies.json") or [])
    for copy in copies:
        for path in copy.get("files") or []:
            known.add(match.norm_path(path))
    loose = [row for row in found["loose"] if match.norm_path((row.get("files") or [""])[0]) not in known]
    payloads["plex_movies.json"] = list(payloads.get("plex_movies.json") or []) + loose
    payloads["movie_copies.json"] = copies
    payloads["movie_extras.json"] = {"bytes": found["extras_bytes"]}
    # Second copies are charted as their own files so the Movies ring adds up.
    for copy in copies:
        if copy.get("media") == "tv" or str(copy.get("id") or "").startswith("tvcopy-"):
            continue
        payloads["plex_movies.json"].append({
            "id": copy["id"], "title": "%s · second copy" % copy["title"],
            "year": 0, "bytes": copy["bytes"], "files": copy["files"],
            "path": os.path.dirname(copy["path"]), "added_at": None,
            "guids": [], "rating_key": "", "second_copy": True,
        })
    return payloads


def disk_movie_rows(cfg, store, movies, plex_items, mappings, movie_roots) -> Dict[str, List]:
    """Video files from the last scan that the library list does not already chart."""
    report = store.display_reclaim_report() if store is not None else None
    root = str((report or {}).get("scan_root") or getattr(cfg, "scan_path", "") or "")
    accounted = _accounted_movie_paths(movies, plex_items, mappings)
    copies = []
    loose = []
    extras_bytes = 0
    roots = [match.norm_path(path) for path in (movie_roots or []) if path]
    for row in (report or {}).get("videos") or []:
        rel, size = row[0], int(row[1] or 0)
        path = match.norm_path(rel if os.path.isabs(rel) else os.path.join(root, rel))
        if roots and not any(path == base or path.startswith(base + os.sep) for base in roots):
            continue
        lower = path.lower()
        if lower.endswith(".part"):
            continue
        if _is_extra_path(path):
            extras_bytes += size
            continue
        if path in accounted:
            continue
        parent = os.path.dirname(path)
        if os.path.isabs(path) and parent and os.path.isdir(parent) and not os.path.isfile(path):
            continue
        name = os.path.splitext(os.path.basename(path))[0]
        loose.append({
            "id": _file_token("disk", path),
            "rating_key": "",
            "title": name,
            "year": 0,
            "bytes": size,
            "added_at": row[2] if len(row) > 2 else None,
            "path": parent,
            "files": [path],
            "section_id": "",
            "guids": [],
            "disk_only": True,
        })
    return {"loose": loose, "copies": copies, "extras_bytes": extras_bytes}


def _category_events(movies, series, untracked, space_view, junk_bytes: int) -> List[List]:
    """Current files with dates, for history migration and the estimate. Local only."""
    from .preview.model import parse_ts
    events = []
    for movie in movies or []:
        info = movie.get("movieFile") or {}
        size = int(info.get("size") or movie.get("sizeOnDisk") or 0)
        added = parse_ts(info.get("dateAdded") or movie.get("added"))
        if size and added:
            events.append([added, "movies", size])
    for row in untracked or []:
        size = int(row.get("bytes") or 0)
        added = parse_ts(row.get("added_at"))
        if size and added:
            events.append([added, "movies", size])
    for show in series or []:
        added = parse_ts(show.get("added"))
        size = sonarr_bytes([show])
        if size and added:
            events.append([added, "tv", size])
    roots = (space_view or {}).get("roots") or {}
    events.extend(categories.walk_events(roots.get("music") or [], "music"))
    events.extend(categories.walk_events(roots.get("other") or [], "other"))
    events.extend(categories.walk_events((space_view or {}).get("downloads") or [], "downloads"))
    if junk_bytes:
        events.append([0, "junk", int(junk_bytes)])
    events.sort(key=lambda item: item[0])
    return events


def _space_breakdown(cfg, movies, series, plex_sections, untracked, used: int = 0) -> Dict[str, Any]:
    groups = {"movies": [], "tv": [], "music": [], "other": []}
    for section in plex_sections or []:
        groups[_section_kind(section)].extend(section.get("roots") or [])
    if not any(groups.values()):
        for movie in movies:
            folder = os.path.dirname(match.norm_path(movie.get("path") or ""))
            if folder and folder not in groups["movies"]:
                groups["movies"].append(folder)
        for show in series:
            folder = os.path.dirname(match.norm_path(show.get("path") or ""))
            if folder and folder not in groups["tv"]:
                groups["tv"].append(folder)
    downloads = space.download_roots(cfg.scan_path)
    measured = space.measure_categories([
        ("movies", groups["movies"]),
        ("tv", groups["tv"]),
        ("music", groups["music"]),
        ("other", groups["other"]),
        ("downloads", downloads),
    ])
    if not any(measured.values()):
        return {"quota": {}, "roots": groups, "downloads": downloads}
    managed_roots = [match.norm_path(movie.get("path") or "") for movie in movies if movie.get("path")]
    untracked_bytes = 0
    for row in untracked or []:
        untracked_bytes += int(row.get("bytes") or 0)
    movies_total = measured.get("movies") or radarr_bytes(movies) + untracked_bytes
    managed = max(movies_total - untracked_bytes, 0)
    if managed_roots and measured.get("movies"):
        managed = min(managed, measured["movies"])
    quota = {
        "movies_bytes": movies_total,
        "movies_managed_bytes": managed,
        "movies_untracked_bytes": untracked_bytes,
        "tv_bytes": measured.get("tv") or sonarr_bytes(series),
        "music_bytes": measured.get("music") or 0,
        "downloads_bytes": measured.get("downloads") or 0,
        "other_bytes": (measured.get("other") or 0) + (measured.get("downloads") or 0),
        "other_only_bytes": measured.get("other") or 0,
    }
    accounted = (quota["movies_bytes"] + quota["tv_bytes"] + quota["music_bytes"]
                 + quota["other_only_bytes"] + quota["downloads_bytes"])
    if used and accounted < used:
        quota["other_only_bytes"] += used - accounted
        quota["other_bytes"] += used - accounted
    return {"quota": quota, "roots": groups, "downloads": downloads, "measured": measured}


def _plex_thumb(row: Dict) -> str:
    thumb = str(row.get("thumb") or "")
    if thumb:
        return thumb
    key = str(row.get("rating_key") or "")
    if key:
        return "/library/metadata/%s/thumb" % key
    return ""


def _guid_hit(row: Dict, by_id: Dict) -> Optional[Dict]:
    meta = {"guids": list(row.get("guids") or []), "guid": row.get("guid") or ""}
    for guid_kind, ident in match.guids_from_metadata(meta).items():
        hit = by_id.get((guid_kind, ident))
        if hit is not None:
            return hit
    return None


def _path_hit(row: Dict, kind: str, by_path: Dict, mappings) -> Optional[Dict]:
    paths = _row_paths(row)
    if kind == "movie":
        return match.match_movie_path(paths, by_path, mappings)
    return match.match_show_path(paths, by_path, mappings)


def _attach_plex_items(plex_items, movies, series, movie_by_id, movie_by_path,
                       show_by_id, show_by_path, mappings, plex_for_movie, plex_for_show):
    """Match Plex database rows that Tautulli did not already attach."""
    if not plex_items:
        return
    taken_movies = set(plex_for_movie)
    taken_shows = set(plex_for_show)
    for item in plex_items.values():
        kind_id = item.get("metadata_type")
        if kind_id in (1, "1", "movie"):
            kind, by_id, by_path, taken, bucket, managers = (
                "movie", movie_by_id, movie_by_path, taken_movies, plex_for_movie, movies)
        elif kind_id in (2, "2", "show"):
            kind, by_id, by_path, taken, bucket, managers = (
                "show", show_by_id, show_by_path, taken_shows, plex_for_show, series)
        else:
            continue
        row = {
            "rating_key": item.get("rating_key"),
            "title": item.get("title"),
            "year": item.get("year"),
            "guids": item.get("guids") or [],
            "guid": item.get("guid") or "",
            "files": item.get("files") or [],
            "file": (item.get("files") or [""])[0],
            "thumb": "",
        }
        hit = _guid_hit(row, by_id) or _path_hit(row, kind, by_path, mappings)
        if hit is None or int(hit["id"]) in taken:
            continue
        manager = next((entry for entry in managers if int(entry["id"]) == int(hit["id"])), None)
        if manager is None:
            continue
        taken.add(int(hit["id"]))
        bucket[int(hit["id"])] = row
        manager["_plex_key"] = str(item.get("rating_key") or "")
        manager["_thumb"] = _plex_thumb(row)


def _match_row(store, tautulli, row, kind, items, by_id, by_path, mappings, budget, cfg):
    key = str(row.get("rating_key") or "")
    stamp = str(row.get("updated_at") or row.get("added_at") or "")
    cached = store.plex_meta(key) if key else None
    cached_meta = cached.get("meta") if cached else None
    paths = _row_paths(row)
    if cached_meta and not cached_meta.get("missing"):
        paths = paths or match.metadata_paths(cached_meta)
    work = dict(row)
    work["files"] = paths
    if cached_meta and not cached_meta.get("missing"):
        if not work.get("guids") and cached_meta.get("guids"):
            work["guids"] = list(cached_meta.get("guids") or [])
        if not work.get("guid") and cached_meta.get("guid"):
            work["guid"] = cached_meta.get("guid") or ""
    guid_hit = _guid_hit(work, by_id)
    path_hit = _path_hit(work, kind, by_path, mappings)
    title_hit, ambiguous = match.match_title_year(row.get("title") or "", row.get("year"), items)
    hit = guid_hit or path_hit or (title_hit if not ambiguous else None)
    meta = cached_meta if cached_meta and not cached_meta.get("missing") else None
    need_meta = hit is None
    if need_meta and key and _metadata_due(cached, cfg):
        if budget["left"] > 0:
            budget["left"] -= 1
            fetched = tautulli.metadata(key)
            if fetched is None:
                retry = int(time.time()) + cfg.library_metadata_retry_days * 86400
                store.save_plex_meta(key, stamp, row.get("thumb") or "",
                                     {"missing": True, "retry_at": retry})
            else:
                meta = fetched
                store.save_plex_meta(key, stamp, fetched.get("thumb") or row.get("thumb") or "", fetched)
                fetched_row = dict(work)
                fetched_row["guids"] = list(fetched.get("guids") or [])
                fetched_row["guid"] = fetched.get("guid") or ""
                fetched_row["files"] = paths or match.metadata_paths(fetched)
                guid_hit = guid_hit or _guid_hit(fetched_row, by_id)
                path_hit = path_hit or _path_hit(fetched_row, kind, by_path, mappings)
                hit = guid_hit or path_hit or title_hit
    if hit is None:
        hit = guid_hit or path_hit or title_hit
    thumb = ""
    if meta:
        thumb = meta.get("thumb") or ""
    if not thumb and cached:
        thumb = cached.get("thumb") or ""
    if not thumb:
        thumb = row.get("thumb") or ""
    return hit, thumb


def _metadata_due(cached, cfg) -> bool:
    if not cached or not cached.get("meta"):
        return True
    meta = cached["meta"]
    if meta.get("missing"):
        return int(time.time()) >= int(meta.get("retry_at") or 0)
    return False


def _pull_history(cfg, store, tautulli, incremental_only: bool) -> Tuple[List[Dict], bool]:
    """Load history from the local Tautulli database, or from the API at night."""
    local_rows, local_done = _pull_local_history(cfg, store)
    if local_done:
        return local_rows, True
    state = store.library_meta() or {}
    if state.get("history_complete") or incremental_only:
        known = store.history_ids()
        rows = tautulli.history(known or None, max_pages=1, length=cfg.library_history_page_size)
        if rows:
            store.add_history(rows)
        store.save_library_state(history_source="Tautulli API", history_complete=1)
        return rows, True
    if not _in_history_window(cfg):
        store.save_library_state(history_source="Tautulli media rows")
        return [], False
    cursor = int(state.get("history_cursor") or 0)
    fetched = []
    complete = False
    page_size = cfg.library_history_backfill_size
    for _ in range(cfg.library_history_pages):
        chunk, total = tautulli.history_page_total(cursor, page_size)
        if chunk:
            store.add_history(chunk)
            fetched.extend(chunk)
        cursor += len(chunk)
        if not chunk or (total and cursor >= total) or len(chunk) < page_size:
            complete = True
            break
    store.save_library_state(
        history_cursor=cursor, history_complete=1 if complete else 0,
        history_source="Tautulli API",
    )
    return fetched, complete


def _pull_local_history(cfg, store) -> Tuple[List[Dict], bool]:
    path = localdb.detect_tautulli(cfg.tautulli_db_path)
    if not path:
        return [], False
    state = store.library_meta() or {}
    after = int(state.get("history_max_id") or 0)
    movie_watched, tv_watched = localdb.tautulli_watched_thresholds(path)
    try:
        rows, highest = localdb.read_tautulli_history(path, after, movie_watched, tv_watched)
    except localdb.LocalDbError as exc:
        log.warning("Tautulli database unavailable, using the API: %s", exc)
        return [], False
    if rows:
        store.add_history(_merge_reference_history(store, rows))
    _backfill_history_guids(path, store)
    backfilled_highest = _backfill_history_progress(path, store, movie_watched, tv_watched)
    if backfilled_highest and backfilled_highest > highest:
        highest = backfilled_highest
    store.save_library_state(
        history_max_id=highest, history_complete=1, history_source="Tautulli database",
    )
    return rows, True


def _backfill_history_guids(path: str, store) -> None:
    """Older cached plays were stored before guid was read. Fill it from the local DB."""
    if store is None or store.setting("history_guid_v1", False) or not store.history_needs_guid():
        return
    try:
        movie_watched, tv_watched = localdb.tautulli_watched_thresholds(path)
        rows, _highest = localdb.read_tautulli_history(path, 0, movie_watched, tv_watched)
    except localdb.LocalDbError as exc:
        log.warning("Tautulli database unavailable for guid backfill: %s", exc)
        return
    if rows:
        store.add_history(rows)
    store.save_setting("history_guid_v1", True)


def _merge_reference_history(store, rows: List[Dict]) -> List[Dict]:
    """A resume can arrive after the earlier sessions of the same viewing."""
    if store is None or not rows:
        return rows
    existing = {}
    for row in store.history_rows():
        key = str(row.get("reference_id") or row.get("id") or "")
        if key:
            existing[key] = row
    merged = []
    for row in rows:
        key = str(row.get("reference_id") or row.get("id") or "")
        old = existing.get(key)
        if old:
            row = dict(row)
            if not row.get("duration") and old.get("duration"):
                row["duration"] = old.get("duration")
            old_off = int(old.get("view_offset") or 0)
            new_off = int(row.get("view_offset") or 0)
            if old_off > new_off:
                row["view_offset"] = old.get("view_offset")
                if old.get("percent_complete") not in (None, ""):
                    row["percent_complete"] = old.get("percent_complete")
                if old.get("watched_status") not in (None, ""):
                    row["watched_status"] = old.get("watched_status")
            elif row.get("percent_complete") in (None, "") and row.get("duration"):
                try:
                    pct = int(round(float(new_off) / float(row["duration"]) * 100.0))
                    row["percent_complete"] = max(0, min(100, pct))
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
                if row.get("watched_status") in (None, "") and old.get("watched_status") not in (None, ""):
                    row["watched_status"] = old.get("watched_status")
        merged.append(row)
    return merged


def _backfill_history_progress(path: str, store, movie_watched: int = 85, tv_watched: int = 85) -> int:
    """Rebuild cached plays once when percent was stored as null or sessions were not grouped."""
    if store is None:
        return 0
    if store.setting("history_progress_v1", False):
        return 0
    if not store.history_needs_progress():
        store.save_setting("history_progress_v1", True)
        return 0
    try:
        rows, highest = localdb.read_tautulli_history(path, 0, movie_watched, tv_watched)
    except localdb.LocalDbError as exc:
        log.warning("Tautulli database unavailable for progress backfill: %s", exc)
        return 0
    if rows:
        store.replace_history(rows)
        store.save_library_state(history_max_id=highest)
    store.save_setting("history_progress_v1", True)
    return int(highest or 0)


def _in_history_window(cfg, now: Optional[int] = None) -> bool:
    stamp = time.localtime(now if now is not None else time.time())
    current = stamp.tm_hour * 60 + stamp.tm_min
    start = _clock_minutes(cfg.library_history_window_start)
    end = _clock_minutes(cfg.library_history_window_end)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _clock_minutes(value: str) -> int:
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def _safe_avatar_path(data_dir: str, user_id: Any) -> Optional[str]:
    text = str(user_id or "")
    if not text or len(text) > 64 or not all(ch.isalnum() or ch in "-_" for ch in text):
        return None
    folder = os.path.realpath(os.path.join(os.path.expanduser(data_dir), "avatars"))
    dest = os.path.realpath(os.path.join(folder, "%s.img" % text))
    if not dest.startswith(folder + os.sep):
        return None
    return dest


def _cache_avatars(cfg, tautulli, users) -> None:
    folder = os.path.join(os.path.expanduser(cfg.data_dir), "avatars")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return
    for row in users or []:
        ident = row.get("user_id")
        thumb = str(row.get("thumb") or row.get("user_thumb") or "")
        if ident in (None, "") or not thumb:
            continue
        dest = _safe_avatar_path(cfg.data_dir, ident)
        if not dest:
            continue
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            continue
        try:
            body, _content_type = tautulli.poster(thumb, width=64, height=64)
        except Exception:
            continue
        if not body:
            continue
        try:
            import tempfile
            fd, tmp = tempfile.mkstemp(prefix=".avatar-", dir=folder)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(body)
                os.replace(tmp, dest)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            continue


def avatar_bytes(cfg, user_id: str):
    path = _safe_avatar_path(cfg.data_dir, user_id)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        return None
    kind = "image/jpeg"
    if body.startswith(b"\x89PNG"):
        kind = "image/png"
    elif body.startswith(b"GIF"):
        kind = "image/gif"
    elif body[:4] == b"RIFF":
        kind = "image/webp"
    return body, kind


def has_avatar(cfg, user_id: str) -> bool:
    path = _safe_avatar_path(cfg.data_dir, user_id)
    try:
        return bool(path and os.path.isfile(path) and os.path.getsize(path) > 0)
    except OSError:
        return False


def _load_users(cfg, tautulli) -> List[Dict]:
    path = localdb.detect_tautulli(cfg.tautulli_db_path)
    if path:
        try:
            rows = localdb.read_tautulli_users(path)
            if rows:
                return rows
        except localdb.LocalDbError as exc:
            log.warning("Tautulli users database unavailable, using the API: %s", exc)
    return tautulli.users()


def _enrich_from_plex(cfg, movies_media, shows_media):
    path = localdb.detect_plex(cfg.plex_db_path)
    if not path:
        return movies_media, shows_media, "Tautulli media rows", {}, []
    try:
        items = localdb.read_plex_items(path)
        sections = localdb.read_plex_sections(path)
    except localdb.LocalDbError as exc:
        log.warning("Plex database unavailable, matching by title and year: %s", exc)
        return movies_media, shows_media, "title and year", {}, []
    movies_media = [localdb.enrich_media_row(row, items) for row in movies_media]
    shows_media = [localdb.enrich_media_row(row, items) for row in shows_media]
    return movies_media, shows_media, "Plex database", items, sections


def _history_context(store, rating_key: str) -> Tuple[List[str], str, Any]:
    keys = [str(rating_key or "")]
    title = ""
    year = None
    view = ((store.library_meta() or {}).get("view") or {}) if store is not None else {}
    for entry in view.get("entries") or []:
        src = entry.get("links_src") or {}
        aliases = [str(key) for key in (src.get("alias_keys") or []) if key]
        current = str(src.get("rating_key") or "")
        if str(rating_key) == current or str(rating_key) in aliases:
            for key in [current] + aliases:
                if key and key not in keys:
                    keys.append(key)
            title = entry.get("title") or ""
            year = entry.get("year")
            break
    return keys, title, year


def load_item_history(cfg, store, rating_key: str, show: bool = False) -> List[Dict]:
    """Return cached plays for one title, reading locally or from the API on demand."""
    keys, title, year = _history_context(store, rating_key)
    cached = store.item_history(str(rating_key)) if store is not None else None
    if cached and cached.get("rows"):
        return list(cached["rows"])
    rows = _plays_for_key(store.history_rows() if store is not None else [], rating_key, show,
                          keys, title, year)
    if rows:
        if store is not None:
            store.save_item_history(str(rating_key), rows)
        return rows
    path = localdb.detect_tautulli(cfg.tautulli_db_path)
    if path:
        try:
            movie_watched, tv_watched = localdb.tautulli_watched_thresholds(path)
            local_rows, _highest = localdb.read_tautulli_history(path, 0, movie_watched, tv_watched)
            rows = _plays_for_key(local_rows, rating_key, show, keys, title, year)
            if store is not None:
                store.save_item_history(str(rating_key), rows)
            return rows
        except localdb.LocalDbError as exc:
            log.warning("Tautulli database unavailable for item history: %s", exc)
    tautulli = Tautulli(cfg.tautulli_url, cfg.tautulli_api_key)
    rows = tautulli.history_for(rating_key, show=show)
    if store is not None:
        store.add_history(rows)
        store.save_item_history(str(rating_key), rows)
    return rows


def _plays_for_key(rows: List[Dict], rating_key: str, show: bool,
                   alias_keys: Optional[List[str]] = None, title: str = "",
                   year: Any = None) -> List[Dict]:
    """Plays for one title, including an older rating key, guid, or title and year."""
    keys = set(str(key) for key in (alias_keys or []) if key)
    keys.add(str(rating_key or ""))
    matched = []
    guids = set()
    seen = set()
    for row in rows:
        row_key = str((row.get("grandparent_rating_key") if show else row.get("rating_key")) or "")
        if row_key in keys:
            matched.append(row)
            seen.add(model._play_id(row))
            guid_value = row.get("grandparent_guid") if show else row.get("guid")
            for token in model._guid_keys(guid_value):
                guids.add(token)
    for row in rows:
        ident = model._play_id(row)
        if ident in seen:
            continue
        tokens = model._guid_keys(row.get("grandparent_guid") if show else row.get("guid"))
        if show and not tokens:
            tokens = model._guid_keys(row.get("guid"))
        if guids and guids.intersection(tokens):
            seen.add(ident)
            matched.append(row)
    if matched or not title:
        return matched
    bare = model._play_title(title)
    year_text = str(year or "")
    for row in rows:
        if show:
            if row.get("media_type") != "episode":
                continue
            if model._play_title(row.get("grandparent_title") or "") != bare:
                continue
        else:
            if row.get("media_type") != "movie":
                continue
            if model._play_title(row.get("title") or "") != bare:
                continue
            play_year = str(row.get("year") or "")
            if year_text and play_year and play_year != year_text:
                if not (play_year.isdigit() and year_text.isdigit()
                        and abs(int(play_year) - int(year_text)) <= 1):
                    continue
        ident = model._play_id(row)
        if ident not in seen:
            seen.add(ident)
            matched.append(row)
    return matched


def _row_paths(row: Dict) -> List[str]:
    paths = []
    if row.get("file"):
        paths.append(str(row["file"]))
    for path in row.get("files") or []:
        paths.append(str(path))
    paths.extend(match.metadata_paths(row))
    return paths


def _wrap(rows: List[Dict]) -> Dict:
    return {"response": {"result": "success", "data": {"data": rows,
            "recordsFiltered": len(rows), "recordsTotal": len(rows)}}}


def _quota(store, movies: List[Dict], series: List[Dict]) -> Dict:
    reading = store.latest_reading() if store is not None else None
    used = int(reading["used"]) if reading else 0
    total = int(reading["total"]) if reading else 0
    movie_bytes = radarr_bytes(movies)
    tv_bytes = sonarr_bytes(series)
    other = split_other(used, movie_bytes, tv_bytes)
    history = {"7d": [], "30d": [], "90d": [], "1y": []}
    if store is not None and reading:
        now = int(time.time())
        spans = {"7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "1y": 365 * 86400}
        for key, span in spans.items():
            history[key] = [[ts, 0, 0, used_at, total_at]
                            for ts, used_at, total_at in store.history(now - span)]
    return {
        "used": used, "total": total,
        "other_bytes": other, "junk_bytes": 0,
        "history": history,
    }


def _torrent_client(cfg: Config) -> Optional[transmission.Client]:
    if not cfg.tr_enabled:
        return None
    url = cfg.tr_url or transmission.detect_url()
    if not url:
        return None
    return transmission.Client(url, cfg.tr_username, cfg.tr_password)


def _torrent_flags(cfg: Config, movies: List[Dict], series: List[Dict],
                   store=None) -> Tuple[List[str], List[Dict]]:
    client = _torrent_client(cfg)
    if client is None:
        return [], []
    try:
        rows = transmission.list_torrents(client)
    except transmission.TransmissionError as exc:
        if store is not None:
            from . import alerts
            alerts.note_transmission(store, str(exc))
        return [], []
    if store is not None:
        from . import alerts
        alerts.note_transmission(store, None)
    torrent_exact, torrent_ancestors = _index_torrent_paths(rows)
    flags = []
    for movie in movies:
        if _paths_hit_indexed(_movie_paths(movie), torrent_exact, torrent_ancestors):
            flags.append("movie-%s" % movie["id"])
    for show in series:
        folder = match.norm_path(show.get("path") or "")
        if not folder or not _paths_hit_indexed([folder], torrent_exact, torrent_ancestors):
            continue
        for season in show.get("seasons") or []:
            number = int(season.get("seasonNumber") or 0)
            if number:
                flags.append("season-%s-%s" % (show["id"], number))
    return flags, rows


def _index_torrent_paths(torrents: List[Dict]) -> Tuple[set, set]:
    exact = set()
    ancestors = set()
    for torrent in torrents or []:
        for raw in torrent.get("paths") or []:
            norm = match.norm_path(raw)
            if not norm:
                continue
            exact.add(norm)
            parent = os.path.dirname(norm)
            while parent and parent != os.sep and parent not in ancestors:
                ancestors.add(parent)
                nxt = os.path.dirname(parent)
                if nxt == parent:
                    break
                parent = nxt
    return exact, ancestors


def _paths_hit_indexed(paths: List[str], exact: set, ancestors: set) -> bool:
    for raw in paths:
        norm = match.norm_path(raw)
        if not norm:
            continue
        if norm in exact or norm in ancestors:
            return True
        parent = os.path.dirname(norm)
        while parent and parent != os.sep:
            if parent in exact:
                return True
            nxt = os.path.dirname(parent)
            if nxt == parent:
                break
            parent = nxt
    return False


def _movie_paths(movie: Dict) -> List[str]:
    paths = []
    folder = match.norm_path(movie.get("path") or "")
    if folder:
        paths.append(folder)
    file_path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
    if file_path:
        paths.append(file_path)
    return paths


def _paths_hit(paths: List[str], torrents: List[Dict]) -> bool:
    exact, ancestors = _index_torrent_paths(torrents)
    return _paths_hit_indexed(paths, exact, ancestors)


POSTER_MISS_SECONDS = 86400
POSTER_MAX_BYTES = 8 * 1024 * 1024
_POSTER_FETCH = threading.BoundedSemaphore(3)


def _atomic_write_bytes(dest: str, data: bytes) -> None:
    import tempfile
    folder = os.path.dirname(dest)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def poster_bytes(cfg: Config, store, entry_id: str) -> Optional[Tuple[bytes, str]]:
    """Return a poster, trying Plex, then the manager cover, then a remote URL."""
    folder = os.path.join(os.path.expanduser(cfg.data_dir), "posters")
    os.makedirs(folder, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(entry_id or ""))
    if not safe:
        return None
    if len(safe) > 120:
        safe = safe[:64] + "-" + hashlib.sha1(str(entry_id).encode("utf-8")).hexdigest()[:16]
    body_path = os.path.join(folder, safe + ".img")
    type_path = os.path.join(folder, safe + ".type")
    miss_path = os.path.join(folder, safe + ".miss")
    if os.path.isfile(body_path):
        try:
            with open(body_path, "rb") as fh:
                body = fh.read()
        except OSError:
            return None
        content_type = "image/jpeg"
        if os.path.isfile(type_path):
            try:
                with open(type_path, encoding="utf-8") as fh:
                    content_type = fh.read().strip() or content_type
            except OSError:
                pass
        return body, content_type
    if os.path.isfile(miss_path):
        try:
            with open(miss_path, encoding="utf-8") as fh:
                missed_at = int(fh.read().strip() or "0")
        except (OSError, ValueError):
            missed_at = 0
        if time.time() - missed_at < POSTER_MISS_SECONDS:
            return None
    # A burst of uncached posters must not occupy every Waitress thread.
    if not _POSTER_FETCH.acquire(blocking=False):
        return None
    try:
        try:
            index = cached_index(cfg, store)
        except LibraryError:
            return None
        return _fetch_poster(cfg, index, entry_id, body_path, type_path, miss_path)
    finally:
        _POSTER_FETCH.release()


def _fetch_poster(cfg, index, entry_id, body_path, type_path, miss_path):
    for fetch in _poster_fetches(cfg, index, entry_id):
        try:
            body, content_type = fetch()
        except (ServiceError, OSError, ValueError):
            continue
        kind = _image_type(body, content_type)
        if not kind or len(body) > POSTER_MAX_BYTES:
            continue
        try:
            _atomic_write_bytes(body_path, body)
            _atomic_write_bytes(type_path, kind.encode("utf-8"))
        except OSError:
            return None
        try:
            os.remove(miss_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        return body, kind
    try:
        _atomic_write_bytes(miss_path, str(int(time.time())).encode("utf-8"))
    except OSError:
        pass
    return None


def _image_type(body: bytes, header: str) -> str:
    if not body:
        return ""
    if body.startswith(b"\x89PNG"):
        return "image/png"
    if body.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if body.startswith(b"GIF8"):
        return "image/gif"
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        return "image/webp"
    kind = (header or "").split(";")[0].strip().lower()
    if kind.startswith("image/") and not body.lstrip().startswith(b"<"):
        return kind
    return ""


def _poster_image(images) -> Dict[str, Any]:
    for image in images or []:
        if str(image.get("coverType") or "").lower() == "poster":
            return image
    return {}


def _poster_fetches(cfg: Config, index: Dict[str, Any], entry_id: str):
    fetches = []
    thumb = (index.get("thumbs") or {}).get(entry_id)
    show_id = None
    season_number = None
    if entry_id.startswith("season-"):
        bits = entry_id.split("-")
        if len(bits) == 3 and bits[1].isdigit() and bits[2].isdigit():
            show_id = int(bits[1])
            season_number = int(bits[2])
    if thumb:
        fetches.append(lambda thumb=thumb: Tautulli(cfg.tautulli_url, cfg.tautulli_api_key, timeout=8).poster(thumb))
    if entry_id.startswith("plex-"):
        movie = (index.get("plex_movies") or {}).get(entry_id)
        if movie and not thumb and movie.get("thumb"):
            fetches.append(lambda movie=movie: Tautulli(
                cfg.tautulli_url, cfg.tautulli_api_key, timeout=8).poster(movie["thumb"]))
        return fetches
    if entry_id.startswith("movie-") and entry_id[6:].isdigit():
        movie = (index.get("movies") or {}).get(int(entry_id[6:]))
        if movie:
            fetches.extend(_manager_fetches(cfg, "radarr", movie, None))
    elif entry_id.startswith("show-") and entry_id[5:].isdigit():
        show = (index.get("series") or {}).get(int(entry_id[5:]))
        if show:
            fetches.extend(_manager_fetches(cfg, "sonarr", show, None))
    elif show_id is not None:
        show = (index.get("series") or {}).get(show_id)
        if show:
            season = None
            for row in show.get("seasons") or []:
                if int(row.get("seasonNumber") or 0) == season_number:
                    season = row
                    break
            if season and _poster_image(season.get("images")):
                fetches.extend(_manager_fetches(cfg, "sonarr", show, season))
            show_thumb = (index.get("thumbs") or {}).get("show-%s" % show_id)
            if show_thumb and show_thumb != thumb:
                fetches.append(lambda show_thumb=show_thumb: Tautulli(
                    cfg.tautulli_url, cfg.tautulli_api_key, timeout=8).poster(show_thumb))
            fetches.extend(_manager_fetches(cfg, "sonarr", show, None))
    return fetches


def _manager_fetches(cfg: Config, manager: str, item: Dict, season: Optional[Dict]):
    fetches = []
    item_id = int(item["id"])
    image = _poster_image((season or item).get("images"))
    filename = "poster-500.jpg"
    if season is not None:
        filename = _cover_filename(image.get("url") or "") or ""
        if not filename:
            return fetches
    if manager == "radarr":
        client = Radarr(cfg.radarr_url, cfg.radarr_api_key, timeout=8)
    else:
        client = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key, timeout=8)
    fetches.append(lambda client=client, item_id=item_id, filename=filename: client.poster(item_id, filename))
    cover_url = str(image.get("url") or "")
    remote = str(image.get("remoteUrl") or "")
    if cover_url and cover_url != remote:
        fetches.append(lambda cover_url=cover_url, manager=manager: _fetch_cover_url(cfg, manager, cover_url))
    if remote:
        fetches.append(lambda remote=remote: _fetch_remote(remote))
    return fetches


def _cover_filename(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    name = os.path.basename(path)
    if name.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
        return name
    return ""


def _fetch_cover_url(cfg: Config, manager: str, url: str) -> Tuple[bytes, str]:
    parts = urllib.parse.urlsplit(url)
    path = parts.path or url
    marker = "/MediaCover/"
    at = path.find(marker)
    if at >= 0:
        rest = path[at + len(marker):]
        bits = rest.split("/", 1)
        if len(bits) == 2 and bits[0].isdigit():
            filename = os.path.basename(bits[1])
            if manager == "radarr":
                return Radarr(cfg.radarr_url, cfg.radarr_api_key, timeout=8).poster(int(bits[0]), filename)
            return Sonarr(cfg.sonarr_url, cfg.sonarr_api_key, timeout=8).poster(int(bits[0]), filename)
    if parts.scheme in ("http", "https"):
        return _fetch_remote(url)
    raise ValueError("poster url is not usable")


def _is_public_host(hostname: str) -> bool:
    import ipaddress
    import socket
    import urllib.request
    host = str(hostname or "").strip().lower().strip("[]")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        addr = ipaddress.ip_address(host)
        return not (
            addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_reserved or addr.is_multicast or addr.is_unspecified
        )
    except ValueError:
        pass
    if urllib.request.urlopen is not servarr._ORIG_URLOPEN:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return False
    return True


def _fetch_remote(url: str) -> Tuple[bytes, str]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("remote poster must be http or https")
    if not _is_public_host(parts.hostname or ""):
        raise ValueError("remote poster host is not allowed")
    return servarr.request_bytes(
        "Poster", url, timeout=8,
        max_bytes=POSTER_MAX_BYTES + 1,
        allow_redirects=False,
    )


def keeps_path(cfg: Config) -> str:
    return os.path.join(os.path.expanduser(cfg.data_dir), "keeps.json")


def _keeps_store(cfg: Config, store=None):
    if store is not None:
        return store
    from .storage import Store
    return Store(cfg.db_path)


def _legacy_keep_rows(cfg: Config) -> List[Dict]:
    path = keeps_path(cfg)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = []
    if not isinstance(data, list):
        return rows
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            rows.append({
                "id": str(item["id"]),
                "kept_at": item.get("kept_at"),
                "kept_by": item.get("kept_by") or None,
            })
        elif item:
            rows.append({"id": str(item), "kept_at": None, "kept_by": None})
    return rows


def load_keep_records(cfg: Config, store=None) -> List[Dict]:
    """Kept items with kept_at and kept_by. Old id-only rows read back with both empty.

    Reading does not write. The first keep or unkeep copies those rows into the table.
    """
    store = _keeps_store(cfg, store)
    if store.setting("keeps_migrated"):
        return store.keep_rows()
    rows = store.keep_rows()
    if rows:
        return rows
    return _legacy_keep_rows(cfg)


def load_keeps(cfg: Config, store=None) -> Optional[List[str]]:
    records = load_keep_records(cfg, store)
    if not records and not os.path.isfile(keeps_path(cfg)) and not _keeps_store(cfg, store).setting("keeps_migrated"):
        return None
    return [row["id"] for row in records]


_FILE_WRITE_LOCK = threading.Lock()


def _atomic_write_json(path: str, data: Any) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_keeps_json(cfg: Config, rows: List[Dict]) -> None:
    path = keeps_path(cfg)
    payload = [{
        "id": row["id"],
        "kept_at": row.get("kept_at"),
        "kept_by": row.get("kept_by"),
    } for row in sorted(rows, key=lambda row: row["id"])]
    _atomic_write_json(path, payload)


def save_keeps(cfg: Config, ids: List[str], store=None) -> None:
    """Replace the keep list. Existing kept_at and kept_by stay on ids that remain."""
    with _FILE_WRITE_LOCK:
        store = _keeps_store(cfg, store)
        previous = {row["id"]: row for row in load_keep_records(cfg, store)}
        rows = []
        for item_id in sorted(set(ids)):
            old = previous.get(item_id)
            if old:
                rows.append(old)
            else:
                rows.append({"id": item_id, "kept_at": int(time.time()), "kept_by": None})
        store.replace_keeps(rows)
        store.save_setting("keeps_migrated", True)
        _write_keeps_json(cfg, rows)


def _persist_keeps(cfg: Config, store, rows: List[Dict]) -> None:
    store.replace_keeps(rows)
    store.save_setting("keeps_migrated", True)
    _write_keeps_json(cfg, rows)


def set_keep(cfg: Config, item_id: str, kept: bool, kept_by: Optional[str] = None, store=None) -> List[str]:
    with _FILE_WRITE_LOCK:
        store = _keeps_store(cfg, store)
        records = {row["id"]: row for row in load_keep_records(cfg, store)}
        if kept:
            if item_id not in records:
                name = (kept_by or "").strip() or None
                records[item_id] = {"id": item_id, "kept_at": int(time.time()), "kept_by": name}
        else:
            records.pop(item_id, None)
        rows = list(records.values())
        _persist_keeps(cfg, store, rows)
        return [row["id"] for row in rows]


def unkeep_many(cfg: Config, ids: List[str], store=None) -> List[str]:
    with _FILE_WRITE_LOCK:
        store = _keeps_store(cfg, store)
        drop = set(ids)
        rows = [row for row in load_keep_records(cfg, store) if row["id"] not in drop]
        _persist_keeps(cfg, store, rows)
        return [row["id"] for row in rows]


def _season_overrides(cfg: Config) -> Dict[str, int]:
    found = {}
    raw = getattr(cfg, "library_current_season", "") or ""
    for part in str(raw).split(","):
        if "=" not in part:
            continue
        name, number = part.split("=", 1)
        try:
            found[name.strip()] = int(number.strip())
        except ValueError:
            continue
    path = os.path.join(cfg.data_dir, "season_overrides.json")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            for key, value in stored.items():
                try:
                    found[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
    return found


def save_season_override(cfg: Config, show_id: str, season: int, store=None) -> None:
    with _FILE_WRITE_LOCK:
        path = os.path.join(cfg.data_dir, "season_overrides.json")
        current = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    loaded = json.load(handle)
                    if isinstance(loaded, dict):
                        current = loaded
            except (OSError, ValueError):
                current = {}
        current[str(show_id)] = int(season)
        _atomic_write_json(path, current)
    invalidate()
    if store is not None:
        start_warm(cfg, store, force=True)


def remember_plex_server_id(cfg: Config, tautulli=None) -> str:
    if cfg.plex_server_id:
        return cfg.plex_server_id
    cached = model._cached_plex_server_id(cfg)
    if cached:
        return cached
    ident = ""
    if tautulli is not None:
        for command in ("get_server_info", "get_servers_info"):
            try:
                data = tautulli.cmd(command)
            except Exception:
                continue
            ident = _plex_id_from(data)
            if ident:
                break
    if not ident:
        ident = _plex_id_from_tautulli_files(cfg)
    if ident:
        os.makedirs(cfg.data_dir, exist_ok=True)
        path = os.path.join(cfg.data_dir, "plex_server_id")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(ident)
    return ident


def _plex_id_from(data: Any) -> str:
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return ""
    for key in ("pms_identifier", "machine_identifier", "identifier"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return ""


def _plex_id_from_tautulli_files(cfg: Config) -> str:
    db_path = localdb.detect_tautulli(cfg.tautulli_db_path) or ""
    folders = []
    if db_path:
        folders.append(os.path.dirname(db_path))
        folders.append(os.path.dirname(os.path.dirname(db_path)))
    for folder in folders:
        candidate = os.path.join(folder, "config.ini")
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.strip().startswith("pms_identifier"):
                        return line.split("=", 1)[-1].strip().strip('"')
        except OSError:
            continue
    return ""


_GUARD_LOCK = threading.Lock()
_GUARD_CACHE = {"key": None, "guard": None}  # type: Dict[str, Any]
_CLEAN_CACHE = {"key": None, "report": None}  # type: Dict[str, Any]


def reset_leftover_cache() -> None:
    """Drop the in-memory leftover filter. Tests use this between cases."""
    with _GUARD_LOCK:
        _GUARD_CACHE["key"] = None
        _GUARD_CACHE["guard"] = None
        _CLEAN_CACHE["key"] = None
        _CLEAN_CACHE["report"] = None


def _filter_stamp(cfg: Optional[Config], store) -> Tuple:
    """Scan id and library sync stamp. A new scan or sync rebuilds the filter."""
    scan = store.scan_info() if store is not None else None
    meta = store.library_meta() if store is not None else None
    plex = ""
    plex_mtime = 0
    if cfg is not None:
        plex = str(getattr(cfg, "plex_db_path", "") or "")
        detected = localdb.detect_plex(plex)
        if detected:
            plex = detected
            try:
                plex_mtime = int(os.path.getmtime(detected))
            except OSError:
                plex_mtime = 0
    store_key = str(getattr(store, "path", "") or "")
    return (
        store_key,
        (scan or {}).get("ts"),
        (scan or {}).get("version"),
        (meta or {}).get("library_at"),
        (meta or {}).get("synced_at"),
        plex,
        plex_mtime,
    )


def _prune_nested_paths(paths: List[str]) -> List[str]:
    """Keep unique shortest ancestor paths so overlapping roots aren't walked repeatedly."""
    unique = sorted({p for p in paths if p}, key=lambda p: (len(p), p))
    pruned: List[str] = []
    for path in unique:
        if any(path == parent or path.startswith((parent if parent == os.sep else parent + os.sep)) for parent in pruned):
            continue
        pruned.append(path)
    return pruned


def library_guard(cfg: Optional[Config], store, walk: bool = True) -> Dict[str, Any]:
    """Paths, titles and inodes that leftovers must not list.

    Sonarr and Radarr paths are not enough. Plex library roots, and every
    file Plex knows about, are library content even when no *arr manages them.
    Page requests pass walk=False and use the last saved guard, or paths only.
    """
    stamp = _filter_stamp(cfg, store)
    with _GUARD_LOCK:
        cached = _GUARD_CACHE.get("guard")
        if cached is not None and _GUARD_CACHE.get("key") == stamp:
            return cached
    if not walk:
        if cached is not None:
            return cached
        return _paths_only_guard(cfg, store)
    state = store.library_state() if store is not None else None
    movies = list((state or {}).get("movies") or [])
    series = list((state or {}).get("series") or [])
    paths = []
    titles = set()
    for movie in movies:
        if movie.get("path"):
            paths.append(match.norm_path(movie.get("path")))
        if movie.get("title"):
            titles.add(match.norm_title(movie.get("title")))
    for show in series:
        if show.get("path"):
            paths.append(match.norm_path(show.get("path")))
        if show.get("title"):
            titles.add(match.norm_title(show.get("title")))
    plex_paths, plex_files = _plex_library_paths(cfg)
    paths.extend(plex_paths)
    paths.extend(plex_files)
    pruned = _prune_nested_paths(paths)
    inodes = set()
    for root in pruned:
        if not root:
            continue
        if os.path.isfile(root):
            try:
                info = os.stat(root, follow_symlinks=False)
            except OSError:
                continue
            inodes.add((info.st_dev, info.st_ino))
            continue
        if not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                try:
                    info = os.stat(os.path.join(dirpath, name), follow_symlinks=False)
                except OSError:
                    continue
                inodes.add((info.st_dev, info.st_ino))
    # Keep each path once. Roots and *arr folders often overlap.
    seen = set()
    unique = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            unique.append(path)
    guard = {"paths": unique, "titles": titles, "inodes": inodes}
    with _GUARD_LOCK:
        _GUARD_CACHE["key"] = stamp
        _GUARD_CACHE["guard"] = guard
    return guard


def _plex_library_paths(cfg: Optional[Config]) -> Tuple[List[str], List[str]]:
    """Plex section roots and media file paths, or empty lists."""
    if cfg is None:
        return [], []
    path = localdb.detect_plex(getattr(cfg, "plex_db_path", "") or "")
    if not path:
        return [], []
    roots = []
    files = []
    try:
        for section in localdb.read_plex_sections(path):
            for root in section.get("roots") or []:
                roots.append(match.norm_path(root))
        for item in localdb.read_plex_items(path).values():
            for file_path in item.get("files") or []:
                files.append(match.norm_path(file_path))
    except localdb.LocalDbError as exc:
        log.warning("Plex library paths unavailable for leftover filtering: %s", exc)
        return roots, files
    return roots, files


def _paths_only_guard(cfg: Optional[Config], store) -> Dict[str, Any]:
    """Library paths and titles without walking every file. Safe on a request."""
    state = store.library_state() if store is not None else None
    movies = list((state or {}).get("movies") or [])
    series = list((state or {}).get("series") or [])
    paths = []
    titles = set()
    for movie in movies:
        if movie.get("path"):
            paths.append(match.norm_path(movie.get("path")))
        if movie.get("title"):
            titles.add(match.norm_title(movie.get("title")))
    for show in series:
        if show.get("path"):
            paths.append(match.norm_path(show.get("path")))
        if show.get("title"):
            titles.add(match.norm_title(show.get("title")))
    payloads = (state or {}).get("payloads") or {}
    space_view = payloads.get("space.json") or {}
    for kind in ("movies", "tv"):
        for root in (space_view.get("roots") or {}).get(kind) or []:
            if root:
                paths.append(match.norm_path(str(root)))
    for row in payloads.get("plex_catalog.json") or []:
        for file_path in row.get("files") or []:
            if file_path:
                paths.append(match.norm_path(str(file_path)))
    seen = set()
    unique = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            unique.append(path)
    return {"paths": unique, "titles": titles, "inodes": set()}


def clean_leftover_report(report: Optional[Dict], cfg: Config, store, walk: bool = True) -> Optional[Dict]:
    """Re-apply library exclusion to a cached leftover list.

    The stored scan may predate the current filter, and its paths are relative
    to the scan root.
    """
    if not report:
        return report
    stamp = _filter_stamp(cfg, store)
    cache_key = (stamp, bool(walk))
    if store is not None:
        with _GUARD_LOCK:
            if _CLEAN_CACHE.get("key") in (cache_key, (stamp, True)) and _CLEAN_CACHE.get("report") is not None:
                return _CLEAN_CACHE["report"]
    leftovers = dict(report.get("leftovers") or {})
    items = list(leftovers.get("items") or [])
    root = str(report.get("root") or "")
    if not root and store is not None:
        info = store.scan_info() or {}
        root = str(info.get("root") or "")
    folders = list(leftovers.get("folders") or [])
    if folders:
        items = [item for item in items if _under_download_folder(item.get("path") or "", folders, root)]
    guard = library_guard(cfg, store, walk=walk)
    leftovers["items"] = transmission.without_library(items, guard, root=root)
    cleaned = dict(report)
    cleaned["leftovers"] = leftovers
    has_inodes = bool(guard.get("inodes"))
    if store is not None and (walk or has_inodes):
        with _GUARD_LOCK:
            _CLEAN_CACHE["key"] = (stamp, bool(walk or has_inodes))
            _CLEAN_CACHE["report"] = cleaned
    return cleaned


def _under_download_folder(path: str, folders: List[str], root: str) -> bool:
    """True when a leftover path sits in one of the scanned download folders."""
    absolute = path if os.path.isabs(path) else os.path.join(root or "", path)
    absolute = os.path.realpath(absolute)
    for folder in folders:
        base = folder if os.path.isabs(folder) else os.path.join(root or "", folder)
        base = os.path.realpath(base)
        if absolute == base or absolute.startswith(base + os.sep):
            return True
    return False


def apply_keeps(entries: List[Dict], kept: Optional[List[str]]) -> None:
    if kept is None:
        return
    wanted = set(kept)
    for entry in entries:
        entry["kept"] = entry["id"] in wanted
