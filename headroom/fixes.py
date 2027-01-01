"""Find movie files that Plex or Radarr has lost, and put them back.

Detection uses the library snapshot saved by the last sync. Radarr manual-import
lookups happen only when someone fixes an item. These flows never delete a file.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional
from . import localdb, match, plex, transmission
from .config import Config
from .radarr import Radarr
from .servarr import ServiceError
from .sonarr import Sonarr

GROUPS = (
    ("missing_plex", "Missing in Plex"),
    ("missing_radarr", "Not imported"),
    ("not_in_radarr", "Not in Radarr/Sonarr"),
)
GROUP_LABEL = dict(GROUPS)
GROUP_HELP = {
    "missing_plex": "The file is on disk and Radarr or Sonarr has it, but Plex dropped it. Fix rescans Plex.",
    "missing_radarr": "Plex shows this title and Radarr or Sonarr manages it, but this file isn’t the one they track (an extra copy or a download that never got imported). Fix imports it into Radarr or Sonarr.",
    "not_in_radarr": "This title is in Plex, but Radarr or Sonarr doesn’t know about it yet. Fix adds it without searching and imports the existing file.",
}

PLEX_SCAN_WAIT_SECONDS = 120.0
PLEX_SCAN_POLL_SECONDS = 4.0
PLEX_UNNUMBERED_TV_WAIT_SECONDS = 12.0
IMPORT_WAIT_SECONDS = 8.0
IMPORT_POLL_SECONDS = 0.5

_JOB_LOCK = threading.Lock()
_JOB: Dict[str, Any] = {"running": False}
_FIXTURE_LOCK = threading.Lock()
_FIXTURE_RESOLVED: set = set()
_FIXTURE_MATCHES: Dict[str, Dict[str, Any]] = {}
_FIXTURE_IGNORED: Dict[str, Dict[str, Any]] = {}


def reset_fixture_state() -> None:
    with _FIXTURE_LOCK:
        _FIXTURE_RESOLVED.clear()
        _FIXTURE_MATCHES.clear()
        _FIXTURE_IGNORED.clear()


def catalog_rows(plex_items) -> List[Dict[str, Any]]:
    rows = []
    for item in (plex_items or {}).values():
        if item.get("metadata_type") not in (1, "1"):
            continue
        files = localdb.present_files([path for path in (item.get("files") or []) if path])
        if not files:
            continue
        size = localdb.existing_bytes(files)
        if size is None:
            size = int(item.get("size") or 0)
        rows.append({
            "rating_key": str(item.get("rating_key") or ""),
            "title": item.get("title") or "Untitled",
            "year": item.get("year") or 0,
            "files": files,
            "size": size,
            "guids": list(item.get("guids") or []),
            "guid": item.get("guid") or "",
            "section_id": str(item.get("library_section_id") or ""),
            "plex_deleted": bool(item.get("plex_deleted")),
            "added_at": item.get("added_at"),
            "thumb": "/library/metadata/%s/thumb" % item.get("rating_key"),
        })
    return rows


def detect(payloads: Dict[str, Any], mappings=None) -> Dict[str, Any]:
    """Group movie files that Plex or Radarr is missing. No service calls."""
    movies = list(payloads.get("radarr_movies.json") or [])
    catalog = list(payloads.get("plex_catalog.json") or [])
    untracked_movies = list(payloads.get("plex_movies.json") or [])
    torrents = list(payloads.get("_torrents") or [])
    copies = {
        match.norm_path(path)
        for row in (payloads.get("movie_copies.json") or [])
        for path in (row.get("files") or [])
    }
    present_cache: Dict[str, bool] = {}

    def is_present(p: str) -> bool:
        if p not in present_cache:
            present_cache[p] = _present(p)
        return present_cache[p]

    live_paths = set()
    deleted_files = []
    # Pre-index catalog by id, path, folder, and normalized title for O(M+C) matching.
    cat_by_id: Dict[str, List[Dict]] = {}
    cat_by_path: Dict[str, List[Dict]] = {}
    cat_by_dir: Dict[str, List[Dict]] = {}
    cat_by_title: Dict[str, List[Dict]] = {}
    for item in catalog:
        mapped_files = [_mapped(path, mappings) for path in item.get("files") or []]
        if item.get("plex_deleted"):
            for path in mapped_files:
                deleted_files.append((path, item))
        else:
            live_paths.update(mapped_files)
        for kind, ident in match.guids_from_metadata(item).items():
            cat_by_id.setdefault("%s:%s" % (kind, ident), []).append(item)
        for path in mapped_files:
            if not path:
                continue
            cat_by_path.setdefault(path, []).append(item)
            parent = os.path.dirname(path)
            if parent:
                cat_by_dir.setdefault(parent, []).append(item)
        ntitle = match.norm_title(item.get("title") or "")
        if ntitle:
            cat_by_title.setdefault(ntitle, []).append(item)

    untracked_by_title: Dict[str, List[Dict]] = {}
    for row in untracked_movies:
        ntitle = match.norm_title(row.get("title") or "")
        if ntitle:
            untracked_by_title.setdefault(ntitle, []).append(row)

    radarr_paths = set()
    movies_by_title: Dict[str, List[Dict]] = {}
    for movie in movies:
        path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if path and movie.get("radarrHasFile", movie.get("hasFile")):
            radarr_paths.add(path)
        ntitle = match.norm_title(movie.get("title") or "")
        if ntitle:
            movies_by_title.setdefault(ntitle, []).append(movie)

    items = []
    seen = set()

    def add(item):
        path = match.norm_path(item.get("path") or "")
        if not path or path in seen or path in copies:
            return
        seen.add(path)
        items.append(item)

    for path, plex_item in deleted_files:
        if not is_present(path):
            continue
        add(_row(
            "missing_plex", path, _row_bytes(path, plex_item.get("files")),
            plex_item.get("title"), plex_item.get("year"),
            section_id=plex_item.get("section_id"),
            rating_key=plex_item.get("rating_key"),
            guids=plex_item.get("guids"),
            problem="Plex marked this film deleted, but the file is still on disk.",
            action="Scan %s in Plex." % _folder_label(path),
            torrents=torrents,
        ))

    movie_section = _movie_section(catalog)
    for row in untracked_movies:
        if not row.get("disk_only"):
            continue
        path = match.norm_path(((row.get("files") or [""])[0]) or "")
        if not path or path in live_paths or not is_present(path):
            continue
        add(_row(
            "missing_plex", path, _row_bytes(path, row.get("files")),
            row.get("title"), row.get("year"),
            section_id=row.get("section_id") or movie_section,
            problem="The file is on disk, and Plex has no item for it.",
            action="Scan %s in Plex." % _folder_label(path),
            torrents=torrents,
        ))

    def candidate_catalog_for(movie: Dict) -> List[Dict]:
        pool: List[Dict] = []
        seen_obj = set()

        def push(seq):
            for it in seq or ():
                oid = id(it)
                if oid not in seen_obj:
                    seen_obj.add(oid)
                    pool.append(it)

        if movie.get("tmdbId"):
            push(cat_by_id.get("tmdb:%s" % movie.get("tmdbId")))
        if movie.get("imdbId"):
            push(cat_by_id.get("imdb:%s" % str(movie.get("imdbId")).lower()))
        mp = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if mp:
            push(cat_by_path.get(mp))
        folder = match.norm_path(movie.get("path") or "")
        if folder:
            push(cat_by_dir.get(folder))
        ntitle = match.norm_title(movie.get("title") or "")
        if ntitle:
            push(cat_by_title.get(ntitle))
        return pool

    matched_keys = set()
    for movie in movies:
        cands = candidate_catalog_for(movie)
        for item in cands:
            if not item.get("plex_deleted") and _same_film(movie, item, mappings):
                matched_keys.add(str(item.get("rating_key") or ""))
        if movie.get("radarrHasFile", _radarr_had_file(movie)):
            continue
        ntitle = match.norm_title(movie.get("title") or "")
        hits = _files_for_movie(movie, cands, untracked_by_title.get(ntitle) or [], mappings, is_present)
        if not hits:
            continue
        path, plex_item, confidence, candidates = hits[0]
        if path in seen or path in radarr_paths:
            continue
        warning = ""
        ambiguous = False
        if candidates > 1:
            warning = "More than one file could belong to this Radarr movie."
            ambiguous = True
        elif confidence == "title":
            warning = "Matched by title only. Check this is the right film."
            ambiguous = True
        folder = _movie_folder(movie)
        action = "Import into Radarr and move to %s." % (folder or "the movie folder")
        if _torrent_ids(path, torrents):
            action = "Remove the torrent and keep the file, then " + action[0].lower() + action[1:]
        group = "missing_plex" if path not in live_paths else "missing_radarr"
        if group == "missing_plex":
            problem = "Radarr has no file, and Plex is not pointing at the file on disk."
            action = "Scan %s in Plex." % _folder_label(path)
        else:
            problem = "Radarr has this movie with no file, and the file is on disk."
        row = _row(
            group, path, _row_bytes(path, (plex_item or {}).get("files")),
            movie.get("title") or (plex_item or {}).get("title"),
            movie.get("year") or (plex_item or {}).get("year"),
            section_id=(plex_item or {}).get("section_id") or (plex_item or {}).get("library_section_id"),
            rating_key=(plex_item or {}).get("rating_key"),
            guids=(plex_item or {}).get("guids"),
            radarr_id=movie.get("id"),
            problem=problem, action=action, warning=warning, ambiguous=ambiguous,
            torrents=torrents, dest=folder,
        )
        if movie_section:
            row["movie_section_id"] = movie_section
        add(row)

    for item in catalog:
        if item.get("plex_deleted"):
            continue
        key = str(item.get("rating_key") or "")
        if key and key in matched_keys:
            continue
        path = _mapped((item.get("files") or [""])[0], mappings)
        if not path or path not in live_paths or not is_present(path):
            continue
        if path in radarr_paths or path in seen:
            continue
        ids = match.guids_from_metadata(item)
        warning = ""
        ambiguous = False
        if not ids.get("tmdb"):
            warning = "Plex has no TMDb id for this film, so Radarr cannot add it safely."
            ambiguous = True
        title_hits = movies_by_title.get(match.norm_title(item.get("title") or "")) or []
        if title_hits and any(_could_be_same_film(movie, item) for movie in title_hits):
            warning = "A Radarr movie has a similar title. Check this is a different film."
            ambiguous = True
        folder = "Movies/%s (%s)" % (item.get("title") or "Title", item.get("year") or "")
        folder = folder.replace(" ()", "")
        action = "Add it to Radarr, then import and move to %s." % folder
        if _torrent_ids(path, torrents):
            action = "Remove the torrent and keep the file, then " + action[0].lower() + action[1:]
        row = _row(
            "not_in_radarr", path, _row_bytes(path, item.get("files")),
            item.get("title"), item.get("year"),
            section_id=item.get("section_id"),
            rating_key=key, guids=item.get("guids"),
            tmdb_id=ids.get("tmdb"),
            problem="Plex has this film, and Radarr does not.",
            action=action, warning=warning, ambiguous=ambiguous,
            torrents=torrents, dest=folder,
        )
        if movie_section:
            row["movie_section_id"] = movie_section
        add(row)

    _detect_tv(payloads, mappings, items, seen, torrents)
    _stamp_rows(items, payloads)
    groups = []
    for key, label in GROUPS:
        rows = [item for item in items if item["group"] == key]
        rows.sort(key=lambda item: (-int(item.get("bytes") or 0), item.get("title") or ""))
        groups.append({
            "key": key,
            "label": label,
            "help": GROUP_HELP[key],
            "count": len(rows),
            "bytes": sum(int(item.get("bytes") or 0) for item in rows),
            "items": rows,
        })
    return {
        "count": len(items),
        "fixable": sum(1 for item in items if item.get("selectable")),
        "bytes": sum(int(item.get("bytes") or 0) for item in items),
        "groups": groups,
    }


def fixture_fixes() -> Dict[str, Any]:
    """Sample rows for the fixture screens. Live mode never uses these."""
    samples = [
        ("missing_plex", "fix-odyssey", "The Odyssey", 2026, "/home/preview/files/Movies/The.Odyssey.2026.mkv", 18_400_000_000,
         "Plex marked this film deleted, but the file is still on disk.", "Scan Movies in Plex.", "", False),
        ("missing_plex", "fix-predator", "Predator: Badlands", 2025, "/home/preview/files/Movies/Predator.Badlands.2025.mkv", 14_200_000_000,
         "Plex marked this film deleted, but the file is still on disk.", "Scan Movies in Plex.", "", False),
        ("missing_plex", "fix-hail", "Project Hail Mary", 2026, "/home/preview/files/Movies/Project.Hail.Mary.2026.mkv", 16_800_000_000,
         "The file is on disk, and Plex has no item for it.", "Scan Movies in Plex.", "", False),
        ("missing_radarr", "fix-hunger", "The Hunger Games: Sunrise on the Reaping", 2026,
         "/home/preview/files/Movies/The Hunger Games Sunrise on the Reaping (2026)/sunrise.mkv", 12_600_000_000,
         "Radarr has this movie with no file, and the file is on disk.",
         "Import into Radarr and move to Movies/The Hunger Games: Sunrise on the Reaping (2026)/.", "", False),
        ("missing_radarr", "fix-me-before", "Me Before You", 2016,
         "/home/preview/files/Movies/Me Before You (2016)/me-before-you.mkv", 8_100_000_000,
         "Radarr has this movie with no file, and the file is on disk.",
         "Remove the torrent and keep the file, then import into Radarr and move to Movies/Me Before You (2016)/.",
         "", False),
        ("not_in_radarr", "fix-plex-only", "Harbor Lights", 2021,
         "/home/preview/files/Movies/Harbor Lights (2021)/harbor-lights.mkv", 9_400_000_000,
         "Plex has this film, and Radarr does not.",
         "Add it to Radarr, then import and move to Movies/Harbor Lights (2021)/.", "", False),
        ("missing_plex", "fix-south-park", "South Park", 1997,
         "/home/preview/files/TV/South Park/Season 27/South.Park.S27E06.mkv", 650_000_000,
         "The episode file is on disk, and Plex has no item for it.", "Scan TV/South Park/Season 27 in Plex.", "", False),
        ("missing_radarr", "fix-untracked-ep", "South Park", 1997,
         "/home/preview/files/TV/South Park/Season 27/South.Park.S27E06.mkv", 650_000_000,
         "The episode file is on disk, and Sonarr does not track it.", "Import the file into Sonarr.", "", False),
        ("not_in_radarr", "fix-solar", "Solar System", 2024,
         "/home/preview/files/TV/Solar System", 8_460_000_000,
         "This show folder is on disk, and Sonarr does not have it.",
         "Add it to Sonarr, then rescan the existing files.", "", False),
        ("not_in_radarr", "fix-ambiguous", "The Return", 2024,
         "/home/preview/files/Movies/The.Return.2024.mkv", 7_200_000_000,
         "Plex has this film, and Radarr does not.",
         "Add it to Radarr, then import and move to Movies/The Return (2024)/.",
         "Plex has no TMDb id for this film, so Radarr cannot add it safely.", True),
        ("not_in_radarr", "fix-show-title", "Cesar Millan: Better Human Better Dog", 2021,
         "/home/preview/files/TV/Cesar Millan - Better Human Better Dog", 6_100_000_000,
         "This show folder is on disk, and Sonarr does not have it.",
         "Add it to Sonarr, then rescan the existing files.",
         "Matched by title only. Check this is the right show.", True),
        ("not_in_radarr", "fix-fanedit", "ROTS Ultimate Edition U KifoPL", 0,
         "/home/preview/files/Movies/ROTS Ultimate Edition u-KifoPL.mp4", 11_400_000_000,
         "Plex has this film, and Radarr does not.",
         "Add it to Radarr, then import and move to Movies/ROTS Ultimate Edition U KifoPL.",
         "Plex has no TMDb id for this film, so Radarr cannot add it safely.", True),
    ]
    items = []
    for group, item_id, title, year, path, size, problem, action, warning, ambiguous in samples:
        items.append({
            "id": item_id, "group": group, "title": title, "year": year,
            "path": path, "path_label": middle_path(path), "bytes": size,
            "problem": problem, "action": action, "warning": warning,
            "ambiguous": ambiguous, "selectable": not ambiguous,
            "poster_id": item_id, "section_id": "1",
            "media": "tv" if "/TV/" in path else "movie",
            "app": "Plex" if group == "missing_plex" else ("Sonarr" if "/TV/" in path else "Radarr"),
            "torrent": "torrent" in action.lower() or "Remove the torrent" in action,
            "added_ts": 1_704_067_200, "last_watched_ts": None if ambiguous or group != "missing_radarr" else 1_735_689_600,
            "warning_kind": (
                "choose_movie" if item_id == "fix-ambiguous" else
                ("confirm_show" if item_id == "fix-show-title" else
                 ("no_match" if item_id == "fix-fanedit" else ""))
            ),
            "needs_decision": item_id == "fix-fanedit",
            "candidates": (
                [
                    {"tmdb_id": "1043905", "title": "The Return", "year": 2024, "poster": "", "overview": "Odysseus washes ashore on Ithaca after twenty years away."},
                    {"tmdb_id": "998120", "title": "The Return", "year": 2023, "poster": "", "overview": "A thriller set in a quiet coastal town."},
                ] if item_id == "fix-ambiguous" else (
                [
                    {"tvdb_id": "406512", "title": "Cesar Millan: Better Human Better Dog", "year": 2021, "network": "National Geographic", "poster": ""},
                ] if item_id == "fix-show-title" else [])
            ),
        })
    groups = []
    for key, label in GROUPS:
        rows = [item for item in items if item["group"] == key]
        groups.append({
            "key": key, "label": label, "help": GROUP_HELP[key], "count": len(rows),
            "bytes": sum(item["bytes"] for item in rows), "items": rows,
        })
    return {
        "count": len(items),
        "fixable": sum(1 for item in items if item.get("selectable")),
        "bytes": sum(item["bytes"] for item in items),
        "groups": groups,
    }


def _stamp_rows(items, payloads) -> None:
    from .preview.model import parse_ts
    catalog = {str(item.get("rating_key") or ""): item for item in payloads.get("plex_catalog.json") or []}
    watch = ((payloads.get("plex_watch.json") or {}).get("items") or {})
    disk = {}
    for row in payloads.get("plex_movies.json") or []:
        path = match.norm_path(((row.get("files") or [""])[0]) or "")
        if path:
            disk[path] = row
    for item in items:
        source = catalog.get(str(item.get("rating_key") or "")) or disk.get(item.get("path") or "") or {}
        item["added_ts"] = parse_ts(source.get("added_at"))
        seen = watch.get(str(item.get("rating_key") or "")) or {}
        item["last_watched_ts"] = parse_ts(seen.get("last_viewed_at"))


def middle_path(path: str, keep: int = 16) -> str:
    text = str(path or "")
    if len(text) <= keep * 2 + 1:
        return text
    return text[:keep] + "…" + text[-keep:]


_JOB_CANCEL = threading.Event()


def job_status() -> Dict[str, Any]:
    with _JOB_LOCK:
        return dict(_JOB)


def cancel_job() -> Dict[str, Any]:
    with _JOB_LOCK:
        if not _JOB.get("running"):
            return {"ok": False, "error": "No library fix job is running."}
        _JOB_CANCEL.set()
        _JOB["cancelling"] = True
        return {"ok": True, "message": "Stopping after the current item…"}


def start_job(cfg: Config, store, items: List[Dict[str, Any]], fixture: bool = False) -> Dict[str, Any]:
    with _JOB_LOCK:
        if _JOB.get("running"):
            raise RuntimeError("A fix is already running.")
        _JOB_CANCEL.clear()
        _JOB.clear()
        _JOB.update({
            "running": True,
            "cancelling": False,
            "cancelled": False,
            "total": len(items),
            "done": 0,
            "current": "",
            "current_id": "",
            "item_ids": [str(item.get("id") or "") for item in items],
            "results": [],
        })
    thread = threading.Thread(
        target=_run_job, args=(cfg, store, list(items), fixture),
        name="headroom-library-fixes", daemon=True)
    thread.start()
    return job_status()


def _run_job(cfg, store, items, fixture):
    try:
        try:
            os.nice(19)
        except OSError:
            pass
        results = []
        synced_at = 0
        if not fixture and store is not None:
            try:
                synced_at = int((store.library_meta() or {}).get("synced_at") or 0)
            except Exception:
                synced_at = 0
        for index, item in enumerate(items):
            if _JOB_CANCEL.is_set():
                with _JOB_LOCK:
                    _JOB["cancelled"] = True
                break
            with _JOB_LOCK:
                _JOB["current"] = item.get("title") or item.get("id")
                _JOB["current_id"] = str(item.get("id") or "")
            if fixture:
                result = _result(item, "Fixed", "Sample data. Nothing was changed.")
            else:
                try:
                    result = apply_fix(cfg, store, item)
                except Exception as exc:
                    result = _result(item, "Failed", str(exc))
            results.append(result)
            if result.get("status") == "Fixed":
                item_id = str(item.get("id") or "")
                if item_id:
                    if fixture:
                        with _FIXTURE_LOCK:
                            _FIXTURE_RESOLVED.add(item_id)
                    elif store is not None:
                        try:
                            store.mark_fix_resolved(item_id, synced_at)
                        except Exception:
                            pass
            if store is not None:
                try:
                    store.add_fix_log(result)
                except Exception:
                    pass
            with _JOB_LOCK:
                _JOB["done"] = index + 1
                _JOB["results"] = list(results)
            if index + 1 < len(items):
                if _JOB_CANCEL.wait(0.4):
                    with _JOB_LOCK:
                        _JOB["cancelled"] = True
                    break
    finally:
        with _JOB_LOCK:
            _JOB["running"] = False
            _JOB["cancelling"] = False
            _JOB["current"] = ""
            _JOB["current_id"] = ""
    if not fixture and store is not None:
        try:
            from . import library
            library.mark_dirty(store, "fixes")
        except Exception:
            pass


def apply_fix(cfg: Config, store, item: Dict[str, Any]) -> Dict[str, Any]:
    path = match.norm_path(item.get("path") or "")
    if item.get("media") == "tv":
        return _apply_tv(cfg, item, path)
    if not path or not os.path.isfile(path):
        return _result(item, "Failed", "The file is no longer on disk.")
    group = item.get("group")
    if group == "missing_plex":
        return _fix_missing_plex(cfg, item, path, os.path.dirname(path))
    if group == "missing_radarr":
        return _import_existing(cfg, item, path, int(item.get("radarr_id") or 0))
    if group == "not_in_radarr":
        movie_id = _add_movie(cfg, item)
        item = dict(item)
        item["radarr_id"] = movie_id
        return _import_existing(cfg, item, path, movie_id)
    return _result(item, "Failed", "Unknown fix.")


def _detect_tv(payloads, mappings, items, seen, torrents) -> None:
    inventory = payloads.get("tv_files.json") or {}
    files = list(inventory.get("files") or [])
    if not files:
        return
    plex_paths = {match.norm_path(path) for path in (inventory.get("plex_paths") or []) if path}
    sonarr_paths = set()
    sonarr_paths_by_series: Dict[int, set] = {}
    for row in (payloads.get("sonarr_files.json") or []):
        norm = match.norm_path(row.get("path") or "")
        if not norm:
            continue
        sonarr_paths.add(norm)
        if row.get("series_id") is not None:
            sonarr_paths_by_series.setdefault(int(row["series_id"]), set()).add(norm)
    episode_cache = payloads.get("sonarr_episodes.json") or {}
    series = list(payloads.get("sonarr_series.json") or [])
    series_by_id = {int(row["id"]): row for row in series if row.get("id") is not None}
    shows = {match.norm_path(row.get("folder") or ""): row for row in (inventory.get("shows") or [])}
    plex_movie_files = set()
    for cat_item in payloads.get("plex_catalog.json") or []:
        if cat_item.get("plex_deleted"):
            continue
        cat_size = int(cat_item.get("size") or 0)
        for cat_path in cat_item.get("files") or []:
            mapped = _mapped(cat_path, mappings)
            if not mapped:
                continue
            bname = os.path.basename(mapped).lower()
            if not bname:
                continue
            fsize = _size(mapped) or cat_size
            if fsize > 0:
                plex_movie_files.add((bname, fsize))

    def add(item):
        path = match.norm_path(item.get("path") or "")
        if not path or path in seen:
            return
        seen.add(path)
        items.append(item)

    for show in inventory.get("shows") or []:
        if show.get("managed"):
            continue
        folder = match.norm_path(show.get("folder") or "")
        if not folder or not os.path.isdir(folder):
            continue
        size = localdb.existing_bytes([row.get("path") for row in show.get("files") or []])
        if not size:
            continue
        tvdb = _tvdb_id(show)
        warning = ""
        ambiguous = False
        if not tvdb:
            warning = "Matched by title only. Check this is the right show."
            ambiguous = True
        row = _row(
            "not_in_radarr", folder, size, show.get("title"), show.get("year"),
            "This show folder is on disk, and Sonarr does not have it.",
            "Add it to Sonarr, then rescan the existing files.",
            torrents, warning=warning, ambiguous=ambiguous,
            section_id=_tv_section(payloads), rating_key=show.get("rating_key"),
            guids=show.get("guids"),
        )
        row["media"] = "tv"
        row["app"] = "Sonarr"
        row["tvdb_id"] = tvdb
        row["folder"] = folder
        add(row)

    for item in files:
        path = match.norm_path(item.get("path") or "")
        if not path or not os.path.isfile(path):
            continue
        folder = match.norm_path(item.get("folder") or "")
        show = shows.get(folder) or {}
        series_row = series_by_id.get(int(show.get("series_id") or 0)) if show.get("series_id") else None
        meta_missing = False
        if series_row:
            sid = int(series_row.get("id") or 0)
            stats = series_row.get("statistics") or {}
            claims_files = int(stats.get("episodeFileCount") or 0) > 0 or int(stats.get("sizeOnDisk") or 0) > 0
            has_tracked = bool(sonarr_paths_by_series.get(sid))
            if (claims_files and not has_tracked) or (bool(episode_cache) and str(sid) not in episode_cache):
                meta_missing = True
        if series_row and not meta_missing and path not in sonarr_paths:
            base_title = show.get("title") or series_row.get("title") or os.path.basename(folder)
            row = _row(
                "missing_radarr", path, _size(path),
                _tv_episode_title(base_title, item, path),
                show.get("year") or series_row.get("year"),
                "The episode file is on disk, and Sonarr does not track it.",
                "Import the file into Sonarr.",
                torrents, section_id=_tv_section(payloads),
                rating_key=show.get("rating_key"),
            )
            row["media"] = "tv"
            row["app"] = "Sonarr"
            row["series_id"] = series_row.get("id")
            row["show_title"] = _strip_trailing_year(base_title, row.get("year"))
            add(row)
            continue
        if path not in plex_paths:
            base_title = show.get("title") or os.path.basename(folder)
            fsize = _size(path)
            warning = ""
            warning_kind = ""
            if not _has_tv_episode_numbering(path):
                warning_kind = "unscannable_tv"
                if (os.path.basename(path).lower(), fsize) in plex_movie_files:
                    warning = "Duplicate of a file already in Plex Movies; Plex’s TV scanner skips files without SxxExx numbering."
                else:
                    warning = "Filename has no SxxExx episode number, so Plex’s TV scanner skips it. Rename with SxxExx or ignore."
            row = _row(
                "missing_plex", path, fsize,
                _tv_episode_title(base_title, item, path),
                show.get("year"),
                "The episode file is on disk, and Plex has no item for it.",
                "Scan %s in Plex." % _folder_label(path),
                torrents, warning=warning, ambiguous=False,
                section_id=_tv_section(payloads),
                rating_key=show.get("rating_key"),
            )
            row["media"] = "tv"
            row["app"] = "Plex"
            row["show_title"] = _strip_trailing_year(base_title, row.get("year"))
            if warning_kind:
                row["warning_kind"] = warning_kind
            if series_row:
                row["series_id"] = series_row.get("id")
            add(row)


def _strip_trailing_year(title: str, year: Any) -> str:
    text = str(title or "").strip()
    try:
        yr = int(year or 0)
    except (TypeError, ValueError):
        yr = 0
    if yr > 0 and text:
        stripped = re.sub(r"\s*\(%d\)\s*$" % yr, "", text).strip()
        if stripped:
            return stripped
    return text


def _tv_episode_title(base_title: str, item: Dict[str, Any], path: str) -> str:
    base = _strip_trailing_year(base_title or os.path.basename(os.path.dirname(path)), item.get("year"))
    if item.get("season") is not None and item.get("episode") is not None:
        return "%s · S%02dE%02d" % (base, int(item["season"]), int(item["episode"]))
    stem = os.path.splitext(os.path.basename(path))[0]
    clean_stem, _ = clean_lookup_term(stem)
    if clean_stem:
        norm_base = match.norm_title(base)
        norm_stem = match.norm_title(clean_stem)
        if norm_base and (norm_stem == norm_base or norm_stem.startswith(norm_base + " ")):
            return clean_stem
        if base:
            return "%s · %s" % (base, clean_stem)
        return clean_stem
    return base


def _tvdb_id(show) -> str:
    if show.get("tvdb"):
        return str(show.get("tvdb"))
    for guid in list(show.get("guids") or []) + [show.get("guid") or ""]:
        text = str(guid or "")
        if "tvdb://" in text:
            return text.split("tvdb://", 1)[1].split("?")[0].strip("/")
        if text.startswith("tvdb:"):
            return text.split(":", 1)[1]
    return ""


def _tv_section(payloads) -> str:
    inventory = payloads.get("tv_files.json") or {}
    for show in inventory.get("shows") or []:
        if show.get("section_id"):
            return str(show.get("section_id"))
    libs = payloads.get("get_libraries.json")
    if isinstance(libs, dict):
        libs = ((libs.get("response") or {}).get("data")) or []
    for lib in libs or []:
        if not isinstance(lib, dict):
            continue
        sec_type = str(lib.get("section_type") or "").lower()
        sec_id = lib.get("section_id")
        if sec_type in ("show", "2") and sec_id:
            return str(sec_id)
    return ""


_TV_NUMBERING_RE = re.compile(
    r"(?:S\d{1,2}E\d{1,3}|\b\d{1,2}x\d{2,3}\b|\b(?:19|20)\d{2}[.\-_ ]\d{2}[.\-_ ]\d{2}\b|\bE\d{2,3}\b)",
    re.IGNORECASE,
)
_TV_SXEX_RE = re.compile(r"(?:S(\d{1,2})E(\d{1,3})|\b(\d{1,2})x(\d{1,3})\b)", re.IGNORECASE)
_TV_STANDALONE_EP_RE = re.compile(
    r"(?:\bE(\d{1,3})\b|\bEp\.?\s*(\d{1,3})\b|\bEpisode\s+(\d{1,3})\b)",
    re.IGNORECASE,
)
_SEASON_DIR_RE = re.compile(r"\bSeason\s*(\d{1,2})\b", re.IGNORECASE)
_EP_PREFIX_RE = re.compile(r"^(?:data|part|chapter)\s*\d+\s*[:.\-–—]\s*", re.IGNORECASE)


def _has_tv_episode_numbering(path: str) -> bool:
    return bool(_TV_NUMBERING_RE.search(os.path.basename(str(path or ""))))


def _norm_ep_text(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    folded = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", folded.lower()).strip()


def _match_sonarr_episodes(path: str, episodes: List[Dict]) -> List[Dict]:
    if not path or not episodes:
        return []
    fname = os.path.basename(path)
    # 1. Explicit SxxExx or 1x02
    m = _TV_SXEX_RE.search(fname)
    if m:
        season = int(m.group(1) if m.group(1) is not None else m.group(3))
        ep_num = int(m.group(2) if m.group(2) is not None else m.group(4))
        hits = [
            ep for ep in episodes
            if int(ep.get("seasonNumber") or 0) == season and int(ep.get("episodeNumber") or 0) == ep_num
        ]
        if hits:
            return hits
    # 2. Standalone E01 / Ep 1 / Episode 1 with Season folder or single-season series
    m_ep = _TV_STANDALONE_EP_RE.search(fname)
    if m_ep:
        ep_num = int(next(g for g in m_ep.groups() if g is not None))
        target_season = None
        parent = os.path.basename(os.path.dirname(path))
        sm = _SEASON_DIR_RE.search(parent)
        if sm:
            target_season = int(sm.group(1))
        else:
            reg_seasons = {
                int(ep.get("seasonNumber") or 0)
                for ep in episodes
                if int(ep.get("seasonNumber") or 0) > 0
            }
            if reg_seasons == {1}:
                target_season = 1
        if target_season is not None:
            hits = [
                ep for ep in episodes
                if int(ep.get("seasonNumber") or 0) == target_season
                and int(ep.get("episodeNumber") or 0) == ep_num
            ]
            if len(hits) == 1:
                return hits
    # 3. Normalized episode title match (diacritic-folded, keeping articles)
    stem = os.path.splitext(fname)[0]
    cleaned = re.sub(r"[._]+", " ", stem)
    cleaned = _RELEASE_TAG_RE.sub("", cleaned)
    cleaned = _TV_SXEX_RE.sub(" ", cleaned)
    cleaned = _TV_STANDALONE_EP_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\((?:19\d{2}|20\d{2})\)", " ", cleaned)
    cleaned = _YEAR_RE.sub(" ", cleaned)
    norm_stem = _norm_ep_text(cleaned)
    if not norm_stem:
        return []
    # Priority A: exact normalized title match
    exact = [ep for ep in episodes if _norm_ep_text(ep.get("title") or "") == norm_stem]
    if len(exact) == 1:
        return exact
    # Priority B: strip leading "Data N:" / "Part N:" / "Chapter N:" and match exact or word-bounded substring
    padded_stem = " %s " % norm_stem
    exact_stripped = []
    contained = []
    for ep in episodes:
        raw_t = str(ep.get("title") or "")
        stripped_t = _EP_PREFIX_RE.sub("", raw_t).strip()
        ep_norm = _norm_ep_text(stripped_t)
        if not ep_norm:
            continue
        if ep_norm == norm_stem:
            exact_stripped.append(ep)
        elif len(ep_norm) >= 6 and (" %s " % ep_norm) in padded_stem:
            contained.append((len(ep_norm), ep))
    if len(exact_stripped) == 1:
        return exact_stripped
    if contained:
        contained.sort(key=lambda pair: -pair[0])
        best_len = contained[0][0]
        top = [ep for ln, ep in contained if ln == best_len]
        if len(top) == 1:
            return top
    return []


def _prepare_sonarr_import_item(chosen: Dict, path: str, series_id: int, ep_ids: List[int]) -> Dict[str, Any]:
    quality = chosen.get("quality")
    q_id = ((quality or {}).get("quality") or {}).get("id") if isinstance(quality, dict) else None
    if not quality or not q_id:
        quality = _infer_quality(path, for_sonarr=True)
    languages = chosen.get("languages") or [{"id": 1, "name": "English"}]
    return {
        "path": chosen.get("path") or path,
        "seriesId": series_id,
        "episodeIds": sorted(ep_ids),
        "quality": quality,
        "languages": languages,
        "releaseGroup": chosen.get("releaseGroup") or "",
        "downloadId": chosen.get("downloadId") or "",
        "indexerFlags": chosen.get("indexerFlags") or 0,
    }


def _import_unmatched_episodes_in_folder(cfg, sonarr: Sonarr, series_id: int, folder: str) -> int:
    """Import episode files in `folder` that Sonarr's rescan didn't automatically link."""
    all_eps = []
    ep_deadline = time.monotonic() + min(5.0, float(IMPORT_WAIT_SECONDS))
    while True:
        try:
            all_eps = sonarr.episodes(series_id) or []
        except Exception:
            all_eps = []
        remaining = ep_deadline - time.monotonic()
        if all_eps or remaining <= 0:
            break
        time.sleep(min(float(IMPORT_POLL_SECONDS), max(0.05, remaining)))
    if not all_eps:
        return 0
    try:
        candidates = sonarr.manual_import(folder, series_id) or []
    except Exception:
        return 0
    claimed_ep_ids = set()
    batch: List[Dict[str, Any]] = []
    for cand in candidates:
        cand_path = match.norm_path(cand.get("path") or "")
        if not cand_path or not os.path.isfile(cand_path):
            continue
        episodes = list(cand.get("episodes") or [])
        if not episodes:
            episodes = _match_sonarr_episodes(cand_path, all_eps)
        if not episodes:
            continue
        if any(ep.get("hasFile") or int(ep.get("episodeFileId") or 0) > 0 for ep in episodes):
            continue
        ep_ids = [int(ep["id"]) for ep in episodes if ep.get("id") is not None]
        if not ep_ids or any(eid in claimed_ep_ids for eid in ep_ids):
            continue
        blocking = _blocking_sonarr_rejections(cand.get("rejections"))
        if blocking:
            continue
        claimed_ep_ids.update(ep_ids)
        _drop_torrent_keep_file(cfg, cand_path)
        batch.append(_prepare_sonarr_import_item(cand, cand_path, series_id, ep_ids))
    if not batch:
        return 0
    sonarr.manual_import_files(batch)
    return len(batch)


def _blocking_sonarr_rejections(rejections) -> List[str]:
    blocking = []
    for rej in rejections or []:
        reason = rej.get("reason") if isinstance(rej, dict) else str(rej)
        text = str(reason or "").strip()
        if not text:
            continue
        low = text.lower()
        if "unable to parse" in low or "episode" in low and "match" in low or "unknown series" in low:
            continue
        blocking.append(text)
    return blocking


def _apply_tv(cfg, item, path) -> Dict[str, Any]:
    group = item.get("group")
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    if group == "missing_plex":
        if not os.path.isfile(path):
            return _result(item, "Failed", "The file is no longer on disk.")
        return _fix_missing_plex(cfg, item, path, folder)
    if group == "missing_radarr":
        return _import_episode(cfg, item, path)
    if group == "not_in_radarr":
        series_id = _add_series(cfg, item)
        sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
        sonarr.rescan(series_id)
        if item.get("section_id"):
            try:
                _scan_plex(cfg, item.get("section_id"), folder)
            except Exception:
                pass
        first_deadline = time.monotonic() + min(4.0, float(IMPORT_WAIT_SECONDS))
        while True:
            try:
                ep_files = sonarr.episode_files(series_id) or []
                if ep_files:
                    return _result(item, "Fixed", "Sonarr has the files.")
            except Exception:
                pass
            remaining = first_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(float(IMPORT_POLL_SECONDS), remaining))
        imported = _import_unmatched_episodes_in_folder(cfg, sonarr, series_id, folder)
        if imported > 0:
            deadline = time.monotonic() + float(IMPORT_WAIT_SECONDS)
            while True:
                try:
                    ep_files = sonarr.episode_files(series_id) or []
                    if ep_files:
                        if item.get("section_id"):
                            try:
                                _scan_plex(cfg, item.get("section_id"), folder)
                            except Exception:
                                pass
                        return _result(item, "Fixed", "Sonarr has the files.")
                except Exception:
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(float(IMPORT_POLL_SECONDS), remaining))
        return _result(item, "Needs attention", "Sonarr rescan requested. The next sync checks that Sonarr sees the files.", pending=True)
    return _result(item, "Failed", "Unknown fix.")


def _import_episode(cfg, item, path) -> Dict[str, Any]:
    series_id = int(item.get("series_id") or 0)
    if series_id <= 0:
        return _result(item, "Needs attention", "No Sonarr series is selected for this file.")
    if not os.path.isfile(path):
        return _result(item, "Failed", "The file is no longer on disk.")
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    folder = os.path.dirname(path)
    candidates = sonarr.manual_import(folder, series_id)
    chosen = _pick_candidate(candidates, path)
    if chosen is None:
        return _result(item, "Needs attention", "Sonarr has no matching episode for this file.")
    episodes = list(chosen.get("episodes") or [])
    if episodes:
        rejections = chosen.get("rejections") or []
        if rejections:
            reason = rejections[0].get("reason") if isinstance(rejections[0], dict) else str(rejections[0])
            return _result(item, "Needs attention", reason or "Sonarr rejected this file.")
    else:
        all_eps = sonarr.episodes(series_id) if hasattr(sonarr, "episodes") else []
        episodes = _match_sonarr_episodes(path, all_eps)
        if not episodes:
            return _result(item, "Needs attention", "Sonarr has no matching episode for this file.")
        for ep in episodes:
            if ep.get("hasFile") or int(ep.get("episodeFileId") or 0) > 0:
                return _result(
                    item,
                    "Needs attention",
                    "Duplicate of S%02dE%02d (%s), which Sonarr already tracks." % (
                        int(ep.get("seasonNumber") or 0),
                        int(ep.get("episodeNumber") or 0),
                        ep.get("title") or "episode",
                    ),
                )
        blocking = _blocking_sonarr_rejections(chosen.get("rejections"))
        if blocking:
            return _result(item, "Needs attention", blocking[0])
    target_ep_ids = {int(ep.get("id")) for ep in episodes if ep.get("id") is not None}
    if not target_ep_ids:
        return _result(item, "Needs attention", "Sonarr has no matching episode for this file.")
    _drop_torrent_keep_file(cfg, path)
    sonarr.manual_import_files([
        _prepare_sonarr_import_item(chosen, path, series_id, sorted(target_ep_ids))
    ])
    deadline = time.monotonic() + float(IMPORT_WAIT_SECONDS)
    while True:
        try:
            ep_files = sonarr.episode_files(series_id) or []
            if any(match.norm_path(f.get("path") or "") == match.norm_path(path) for f in ep_files):
                if item.get("section_id"):
                    try:
                        _scan_plex(cfg, item.get("section_id"), folder)
                    except Exception:
                        pass
                return _result(item, "Fixed", "Sonarr has the file.")
        except Exception:
            pass
        if target_ep_ids and hasattr(sonarr, "episodes"):
            try:
                eps = sonarr.episodes(series_id) or []
                if any(int(ep.get("id") or 0) in target_ep_ids and (ep.get("hasFile") or int(ep.get("episodeFileId") or 0) > 0) for ep in eps):
                    if item.get("section_id"):
                        try:
                            _scan_plex(cfg, item.get("section_id"), folder)
                        except Exception:
                            pass
                    return _result(item, "Fixed", "Sonarr has the file.")
            except Exception:
                pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(float(IMPORT_POLL_SECONDS), max(0.05, remaining)))
    return _result(item, "Needs attention", "The import was sent; Sonarr is still processing it.", pending=True)


def _match_root_by_path(item_path: str, folders: List[Dict]) -> str:
    norm_item = match.norm_path(item_path or "")
    if not norm_item:
        return ""
    best = ""
    for row in folders or []:
        root = match.norm_path(str((row or {}).get("path") or ""))
        if not root:
            continue
        prefix = root if root == os.sep else root + os.sep
        if norm_item == root or norm_item.startswith(prefix):
            if len(root) > len(best):
                best = str(row.get("path") or root)
    return best


def _add_series(cfg, item) -> int:
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    tvdb = str(item.get("tvdb_id") or "")
    hits = []
    if tvdb:
        hits = sonarr.lookup("tvdb:%s" % tvdb)
    if not hits:
        hits = sonarr.lookup(str(item.get("title") or ""))
    if not hits:
        raise RuntimeError("Sonarr could not look up this show.")
    if not tvdb and len(hits) > 1:
        raise RuntimeError("More than one Sonarr show matches this title.")
    lookup = hits[0]
    tvdb_found = str(lookup.get("tvdbId") or "")
    all_series = sonarr.series()
    existing = [row for row in all_series if str(row.get("tvdbId") or "") == tvdb_found]
    if existing:
        return int(existing[0]["id"])
    body = dict(lookup)
    body.pop("id", None)
    body["tvdbId"] = int(tvdb_found) if tvdb_found.isdigit() else lookup.get("tvdbId")
    body["qualityProfileId"] = _sonarr_profile(sonarr, all_series)
    root = _sonarr_root(cfg, sonarr, all_series, item.get("folder") or item.get("path") or "")
    body["rootFolderPath"] = root
    folder = match.norm_path(item.get("folder") or item.get("path") or "")
    root_norm = match.norm_path(root)
    if folder and root_norm and os.path.isdir(folder) and folder != root_norm and folder.startswith(root_norm + os.sep):
        body["path"] = folder
    body["seasonFolder"] = True
    body["monitored"] = False
    body["seriesType"] = body.get("seriesType") or "standard"
    body["tags"] = list(body.get("tags") or [])
    body["addOptions"] = {
        "monitor": "none",
        "searchForMissingEpisodes": False,
        "searchForCutoffUnmetEpisodes": False,
    }
    language = _sonarr_language_profile(sonarr, all_series)
    if language is not None:
        body["languageProfileId"] = language
    else:
        body.pop("languageProfileId", None)
    added = sonarr.add_series(body)
    series_id = int(added.get("id") or 0)
    if series_id <= 0:
        raise RuntimeError("Sonarr did not add the series.")
    return series_id


def _preferred_id(available: List[Dict], used: List[int]) -> Optional[int]:
    valid = [int(row["id"]) for row in available or []
             if isinstance(row, dict) and row.get("id") is not None and int(row["id"]) > 0]
    if not valid:
        return None
    counts: Dict[int, int] = {}
    for ident in used:
        if ident in valid:
            counts[ident] = counts.get(ident, 0) + 1
    if counts:
        return max(valid, key=lambda ident: counts.get(ident, 0))
    return valid[0]


def _sonarr_language_profile(sonarr: Sonarr, all_series: Optional[List[Dict]] = None) -> Optional[int]:
    getter = getattr(sonarr, "language_profiles", None)
    if getter is None:
        return None
    try:
        profiles = getter()
    except ServiceError as exc:
        if exc.status in (404, 405):
            return None
        raise
    series_rows = all_series if all_series is not None else sonarr.series()
    chosen = _preferred_id(profiles, [int(show.get("languageProfileId") or 0) for show in series_rows])
    if chosen is None:
        raise RuntimeError("Sonarr has no language profile.")
    return chosen


def _sonarr_profile(sonarr: Sonarr, all_series: Optional[List[Dict]] = None) -> int:
    series_rows = all_series if all_series is not None else sonarr.series()
    used = [int(show.get("qualityProfileId") or 0) for show in series_rows]
    chosen = _preferred_id(sonarr.quality_profiles(), [ident for ident in used if ident])
    if chosen is not None:
        return chosen
    raise RuntimeError("Sonarr has no quality profile.")


def _sonarr_root(cfg, sonarr: Sonarr, all_series: Optional[List[Dict]] = None, item_path: str = "") -> str:
    folders = sonarr.root_folders()
    matched = _match_root_by_path(item_path, folders)
    if matched:
        return matched
    available = [str(folder.get("path") or "") for folder in folders]
    available = [path for path in available if path]
    if not available:
        raise RuntimeError("Sonarr has no root folder.")
    counts: Dict[str, int] = {}
    for show in (all_series if all_series is not None else sonarr.series()):
        path = str(show.get("rootFolderPath") or "") or os.path.dirname(str(show.get("path") or ""))
        if path:
            key = os.path.normpath(path)
            counts[key] = counts.get(key, 0) + 1
    mapped = str(getattr(cfg, "tv_root", "") or "")
    return max(available, key=lambda path: (
        counts.get(os.path.normpath(path), 0),
        bool(mapped and os.path.normpath(path) == os.path.normpath(mapped)),
    ))


def _radarr_root_paths(radarr: Radarr) -> set:
    if not hasattr(radarr, "root_folders"):
        return set()
    try:
        rows = radarr.root_folders() or []
    except ServiceError:
        return set()
    return {match.norm_path(row.get("path") or "") for row in rows if isinstance(row, dict) and row.get("path")}


def _infer_quality(path: str, for_sonarr: bool = False) -> Dict[str, Any]:
    lower = os.path.basename(str(path or "")).lower()
    web_src = "web" if for_sonarr else "webdl"
    webrip_src = "webRip" if for_sonarr else "webrip"
    if "2160p" in lower or "4k" in lower or "uhd" in lower:
        if "web" in lower:
            quality = {"id": 18, "name": "WEBDL-2160p", "source": web_src, "resolution": 2160}
        else:
            quality = {"id": 19, "name": "Bluray-2160p", "source": "bluray", "resolution": 2160}
    elif "1080p" in lower:
        if "webrip" in lower:
            quality = {"id": 15, "name": "WEBRip-1080p", "source": webrip_src, "resolution": 1080}
        elif "web" in lower:
            quality = {"id": 3, "name": "WEBDL-1080p", "source": web_src, "resolution": 1080}
        else:
            quality = {"id": 7, "name": "Bluray-1080p", "source": "bluray", "resolution": 1080}
    elif "720p" in lower:
        if "webrip" in lower:
            quality = {"id": 14, "name": "WEBRip-720p", "source": webrip_src, "resolution": 720}
        elif "web" in lower:
            quality = {"id": 5, "name": "WEBDL-720p", "source": web_src, "resolution": 720}
        else:
            quality = {"id": 6, "name": "Bluray-720p", "source": "bluray", "resolution": 720}
    elif any(tag in lower for tag in ("dvd", "576p", "480p", "bdrip", "brrip")):
        quality = {"id": 2, "name": "DVD", "source": "dvd", "resolution": 480 if for_sonarr else 0}
    else:
        quality = {"id": 1, "name": "SDTV", "source": "television" if for_sonarr else "tv", "resolution": 480}
    return {"quality": quality, "revision": {"version": 1, "real": 0}}


def _blocking_radarr_rejections(rejections, has_movie_id: bool) -> List[str]:
    blocking = []
    for rej in rejections or []:
        reason = rej.get("reason") if isinstance(rej, dict) else str(rej)
        text = str(reason or "").strip()
        if not text:
            continue
        if has_movie_id and text.lower() in ("unknown movie", "unable to parse file"):
            continue
        blocking.append(text)
    return blocking


def _fallback_movie_candidate(path: str) -> Dict[str, Any]:
    return {
        "path": path,
        "quality": _infer_quality(path, for_sonarr=False),
        "languages": [{"id": 1, "name": "English"}],
        "releaseGroup": "",
        "downloadId": "",
        "indexerFlags": 0,
        "rejections": [],
    }


def _import_existing(cfg, item, path, movie_id: int) -> Dict[str, Any]:
    if movie_id <= 0:
        return _result(item, "Needs attention", "No Radarr movie is selected for this file.")
    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
    folder = match.norm_path(os.path.dirname(path))
    roots = _radarr_root_paths(radarr)
    chosen = None
    if folder in roots:
        # Loose file in a shared Movies root: avoid scanning the entire root folder.
        candidates = radarr.manual_import(path)
        chosen = _pick_candidate(candidates, path)
    else:
        candidates = radarr.manual_import(folder)
        chosen = _pick_candidate(candidates, path)
        if chosen is None:
            candidates = radarr.manual_import(path)
            chosen = _pick_candidate(candidates, path)
    if chosen is None:
        return _result(item, "Needs attention", "Radarr did not offer this file for import.")
    blocking = _blocking_radarr_rejections(chosen.get("rejections"), has_movie_id=movie_id > 0)
    if blocking:
        return _result(item, "Needs attention", blocking[0] or "Radarr rejected this file.")
    chosen = dict(chosen)
    quality = chosen.get("quality")
    q_id = ((quality or {}).get("quality") or {}).get("id") if isinstance(quality, dict) else None
    if not quality or not q_id:
        chosen["quality"] = _infer_quality(path, for_sonarr=False)
    if not chosen.get("languages"):
        chosen["languages"] = [{"id": 1, "name": "English"}]
    _drop_torrent_keep_file(cfg, path)
    radarr.manual_import_files([_import_body(chosen, movie_id)])
    movie = radarr.movie(movie_id)
    new_path = ((movie.get("movieFile") or {}).get("path")) or ""
    old_dir = os.path.dirname(path)
    new_dir = os.path.dirname(new_path) if new_path else (movie.get("path") or "")
    old_section = item.get("section_id")
    target_section = item.get("movie_section_id") or old_section
    if old_section:
        try:
            _scan_plex(cfg, old_section, old_dir)
        except Exception:
            pass
    if target_section and new_dir and (
        match.norm_path(new_dir) != match.norm_path(old_dir)
        or str(target_section) != str(old_section or "")
    ):
        try:
            _scan_plex(cfg, target_section, new_dir)
        except Exception:
            pass
    deadline = time.monotonic() + float(IMPORT_WAIT_SECONDS)
    while not movie.get("hasFile") and time.monotonic() < deadline:
        time.sleep(min(float(IMPORT_POLL_SECONDS), max(0.05, deadline - time.monotonic())))
        try:
            movie = radarr.movie(movie_id)
        except Exception:
            break
    if movie.get("hasFile"):
        return _result(item, "Fixed", "Radarr has the file.")
    return _result(item, "Needs attention", "The import was sent; Radarr is still processing it.", pending=True)


def _add_movie(cfg, item) -> int:
    tmdb = str(item.get("tmdb_id") or "")
    if not tmdb:
        raise RuntimeError("This film has no TMDb id.")
    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
    all_movies = radarr.movies()
    existing = [movie for movie in all_movies if str(movie.get("tmdbId") or "") == tmdb]
    if existing:
        return int(existing[0]["id"])
    lookup = radarr.lookup_tmdb(tmdb)
    if not lookup:
        raise RuntimeError("Radarr could not look up this film.")
    profile = _quality_profile(cfg, radarr, all_movies)
    root = _root_folder(cfg, radarr, all_movies, item.get("path") or "")
    body = dict(lookup)
    body["qualityProfileId"] = profile
    body["rootFolderPath"] = root
    body["monitored"] = True
    body["addOptions"] = {"searchForMovie": False, "monitor": "movieOnly"}
    added = radarr.add_movie(body)
    movie_id = int(added.get("id") or 0)
    if movie_id <= 0:
        raise RuntimeError("Radarr did not add the movie.")
    return movie_id


def _quality_profile(cfg, radarr: Radarr, all_movies: Optional[List[Dict]] = None) -> int:
    wanted = str(getattr(cfg, "radarr_quality_profile", "") or "").strip()
    profiles = radarr.quality_profiles()
    if wanted:
        for profile in profiles:
            if str(profile.get("id")) == wanted or str(profile.get("name") or "") == wanted:
                return int(profile["id"])
    movies = all_movies if all_movies is not None else radarr.movies()
    counts: Dict[int, int] = {}
    for movie in movies:
        ident = int(movie.get("qualityProfileId") or 0)
        if ident:
            counts[ident] = counts.get(ident, 0) + 1
    if counts:
        return max(counts, key=counts.get)
    if profiles:
        return int(profiles[0]["id"])
    raise RuntimeError("Radarr has no quality profile.")


def _root_folder(cfg, radarr: Radarr, all_movies: Optional[List[Dict]] = None, item_path: str = "") -> str:
    wanted = str(getattr(cfg, "radarr_root_folder", "") or "").strip()
    if wanted:
        return wanted
    folders = radarr.root_folders()
    matched = _match_root_by_path(item_path, folders)
    if matched:
        return matched
    movies = all_movies if all_movies is not None else radarr.movies()
    counts: Dict[str, int] = {}
    for movie in movies:
        path = str(movie.get("rootFolderPath") or "")
        if not path:
            folder = os.path.dirname(str(movie.get("path") or ""))
            path = folder
        if path:
            counts[path] = counts.get(path, 0) + 1
    if counts:
        return max(counts, key=counts.get)
    if folders:
        return str(folders[0].get("path") or "")
    raise RuntimeError("Radarr has no root folder.")


def _drop_torrent_keep_file(cfg, path: str) -> None:
    from .library import _torrent_client
    client = _torrent_client(cfg)
    if client is None:
        return
    try:
        rows = transmission.list_torrents(client)
    except transmission.TransmissionError as exc:
        raise RuntimeError("Could not check Transmission before moving the file.") from exc
    target = os.path.realpath(path) if path else ""
    if not target:
        return
    to_drop = []
    for torrent in rows:
        t_hash = str(torrent.get("hash") or "").lower()
        t_files = [os.path.realpath(p) for p in (torrent.get("files") or []) if p]
        t_paths = [os.path.realpath(p) for p in (torrent.get("paths") or []) if p]
        # Only drop torrents that exclusively own this single file (never drop multi-file / season packs).
        if t_files:
            if len(t_files) == 1 and t_files[0] == target:
                to_drop.append(t_hash or torrent.get("id"))
        elif t_paths:
            if target in t_paths and len(t_paths) == 1:
                to_drop.append(t_hash or torrent.get("id"))
    to_drop = [x for x in to_drop if x is not None and x != ""]
    if to_drop:
        transmission.remove_torrents(client, to_drop, delete_data=False)
    if not os.path.isfile(path):
        raise RuntimeError("The file disappeared after the torrent was removed.")


def _scan_plex(cfg, section_id, folder: str) -> None:
    url, token = plex_access(cfg)
    if not url or not token or not section_id or not folder:
        raise RuntimeError("Plex scan needs the server address, token, and library section.")
    plex.refresh_section(url, token, str(section_id), folder)


def plex_access(cfg: Config) -> tuple:
    url = str(getattr(cfg, "plex_server_url", "") or "").strip()
    if not url:
        linked = str(cfg.plex_url or "").strip()
        if linked and "app.plex.tv" not in linked:
            url = linked
    token = str(getattr(cfg, "plex_token", "") or "").strip()
    if not token:
        db_path = localdb.detect_plex(cfg.plex_db_path) or ""
        token = plex.token_near_db(db_path)
    return url.rstrip("/"), token


def _pick_candidate(candidates, path: str) -> Optional[Dict]:
    target = match.norm_path(path)
    hits = [row for row in candidates or [] if match.norm_path(row.get("path") or "") == target]
    if len(hits) == 1:
        return hits[0]
    return None


def _import_body(candidate: Dict, movie_id: int) -> Dict[str, Any]:
    return {
        "path": candidate.get("path"),
        "movieId": int(movie_id),
        "quality": candidate.get("quality"),
        "languages": candidate.get("languages") or [],
        "releaseGroup": candidate.get("releaseGroup") or "",
        "downloadId": candidate.get("downloadId") or "",
        "indexerFlags": candidate.get("indexerFlags") or 0,
    }


def _result(item, status, detail, pending: bool = False) -> Dict[str, Any]:
    row = {
        "id": item.get("id"),
        "title": item.get("title"),
        "status": status,
        "detail": detail,
        "path": item.get("path"),
        "group": item.get("group"),
        "ts": int(time.time()),
    }
    if pending:
        row["pending"] = True
    return row


def _fix_missing_plex(cfg, item, path: str, folder: str) -> Dict[str, Any]:
    section_id = item.get("section_id")
    _scan_plex(cfg, section_id, folder)
    unnumbered_tv = item.get("media") == "tv" and not _has_tv_episode_numbering(path)
    wait_seconds = float(PLEX_UNNUMBERED_TV_WAIT_SECONDS if unnumbered_tv else PLEX_SCAN_WAIT_SECONDS)
    url, token = plex_access(cfg)
    if url and token and section_id:
        deadline = time.monotonic() + wait_seconds
        title = str(item.get("show_title") or item.get("title") or "")
        delay = float(PLEX_SCAN_POLL_SECONDS)
        while True:
            seen = plex.section_has_file(url, token, str(section_id), path, title=title)
            if seen is True:
                return _result(item, "Fixed", "Plex found the file.")
            if seen is None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 16.0)
    if unnumbered_tv:
        return _result(
            item,
            "Needs attention",
            "Plex’s TV scanner skipped this file because the filename has no SxxExx episode number. Rename it or ignore it here.",
        )
    return _result(item, "Needs attention", "Plex is rescanning; this will clear after the next refresh.", pending=True)


def _row(group, path, size, title, year, problem, action, torrents, warning="",
         ambiguous=False, section_id="", rating_key="", guids=None, radarr_id=None,
         tmdb_id=None, dest="") -> Dict[str, Any]:
    path = match.norm_path(path)
    yr = int(year or 0) if str(year or "").isdigit() or isinstance(year, int) else 0
    clean_title = _strip_trailing_year(title or os.path.basename(path), yr)
    return {
        "id": "fix-%s-%s" % (group, hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]),
        "group": group,
        "title": clean_title or os.path.basename(path),
        "year": yr,
        "path": path,
        "path_label": middle_path(path),
        "bytes": int(size or 0),
        "problem": problem,
        "action": action,
        "warning": warning,
        "ambiguous": bool(ambiguous),
        "selectable": not ambiguous,
        "section_id": str(section_id or ""),
        "rating_key": str(rating_key or ""),
        "guids": list(guids or []),
        "radarr_id": radarr_id,
        "tmdb_id": tmdb_id,
        "dest": dest,
        "torrent": bool(_torrent_ids(path, torrents)),
        "poster_id": (("movie-%s" % radarr_id) if radarr_id else (("plex-%s" % rating_key) if rating_key else "")),
        "media": "movie",
        "app": "Plex" if group == "missing_plex" else "Radarr",
        "added_ts": None,
        "last_watched_ts": None,
    }


_CONF_RANK = {"id": 4, "path": 3, "title-year": 2, "title": 1}


def _files_for_movie(movie, catalog, untracked, mappings, is_present=None):
    check = is_present or _present
    hits = []
    for item in catalog:
        paths = [_mapped(path, mappings) for path in item.get("files") or []]
        paths = [path for path in paths if path and check(path)]
        if not paths:
            continue
        confidence = _match_confidence(movie, item, mappings)
        if confidence:
            hits.append((paths[0], item, confidence))
    if not hits:
        for row in untracked:
            paths = [match.norm_path(path) for path in (row.get("files") or []) if path]
            paths = [path for path in paths if check(path)]
            if not paths:
                continue
            conf = _match_confidence(movie, row, mappings)
            if conf:
                hits.append((paths[0], row, conf))
    if not hits:
        return []
    hits.sort(key=lambda h: -_CONF_RANK.get(h[2], 0))
    best = hits[0]
    return [(best[0], best[1], best[2], len(hits))]


def _same_film(movie, item, mappings) -> bool:
    return bool(_match_confidence(movie, item, mappings))


def _could_be_same_film(movie, item) -> bool:
    movie_id_map: Dict[str, str] = {}
    if movie.get("tmdbId"):
        movie_id_map["tmdb"] = str(movie.get("tmdbId"))
    if movie.get("imdbId"):
        movie_id_map["imdb"] = str(movie.get("imdbId")).lower()
    item_id_map = match.guids_from_metadata(item)
    for kind in set(movie_id_map) & set(item_id_map):
        if movie_id_map[kind] != item_id_map[kind]:
            return False
    myear = movie.get("year")
    iyear = item.get("year")
    if myear not in (None, "", 0, "0") and iyear not in (None, "", 0, "0"):
        try:
            if abs(int(myear) - int(iyear)) > 1:
                return False
        except (TypeError, ValueError):
            pass
    return True


def _match_confidence(movie, item, mappings) -> str:
    movie_id_map: Dict[str, str] = {}
    if movie.get("tmdbId"):
        movie_id_map["tmdb"] = str(movie.get("tmdbId"))
    if movie.get("imdbId"):
        movie_id_map["imdb"] = str(movie.get("imdbId")).lower()
    item_id_map = match.guids_from_metadata(item)
    shared_kinds = set(movie_id_map) & set(item_id_map)
    for kind in shared_kinds:
        if movie_id_map[kind] == item_id_map[kind]:
            return "id"
    # If both items declare the same ID namespace and explicitly disagree, they are NOT the same film.
    if shared_kinds:
        return ""
    movie_path = match.norm_path(((movie.get("movieFile") or {}).get("path")) or "")
    folder = match.norm_path(movie.get("path") or "")
    for path in item.get("files") or []:
        mapped = _mapped(path, mappings)
        if movie_path and mapped == movie_path:
            return "path"
        if folder and mapped.startswith(folder + os.sep):
            return "path"
    title = match.norm_title(movie.get("title") or "")
    other = match.norm_title(item.get("title") or "")
    if title and title == other:
        myear = movie.get("year")
        iyear = item.get("year")
        if myear in (None, "", 0, "0") or iyear in (None, "", 0, "0"):
            return "title"
        if _years_close(myear, iyear):
            return "title-year"
        # Explicit years differ by >1 -> different remake/release.
        return ""
    return ""


def _years_close(left, right) -> bool:
    if left in (None, "", 0, "0") or right in (None, "", 0, "0"):
        return False
    try:
        return abs(int(left) - int(right)) <= 1
    except (TypeError, ValueError):
        return False


def _radarr_had_file(movie) -> bool:
    if "radarrHasFile" in movie:
        return bool(movie.get("radarrHasFile"))
    return bool(movie.get("hasFile"))


def _mapped(path, mappings) -> str:
    return match.norm_path(match.rewrite_path(path, mappings) if mappings else path)


def _present(path: str) -> bool:
    return bool(path) and os.path.isfile(path)


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _row_bytes(path: str, files=None) -> int:
    """Size from files that exist on disk now. Old Plex versions are ignored."""
    paths = [match.norm_path(item) for item in (files or []) if item]
    if path and match.norm_path(path) not in paths:
        paths.append(match.norm_path(path))
    sized = localdb.existing_bytes(paths)
    if sized is not None:
        return sized
    return _size(path)


def _movie_section(catalog) -> str:
    counts: Dict[str, int] = {}
    for item in catalog or []:
        section = str(item.get("section_id") or "")
        if section:
            counts[section] = counts.get(section, 0) + 1
    if not counts:
        return ""
    return max(counts, key=counts.get)


def _folder_label(path: str) -> str:
    folder = os.path.basename(os.path.dirname(path)) or "the folder"
    return folder


def _movie_folder(movie) -> str:
    path = str(movie.get("path") or "")
    if not path:
        return ""
    parts = path.rstrip("/").split("/")
    if len(parts) >= 2:
        return "/".join(parts[-2:]) + "/"
    return parts[-1] + "/"


def _torrent_ids(path, torrents) -> List[int]:
    found = []
    target = match.norm_path(path)
    for torrent in torrents or []:
        for claimed in torrent.get("paths") or []:
            claimed = match.norm_path(claimed)
            if target == claimed or target.startswith(claimed + os.sep) or claimed == os.path.dirname(target):
                if torrent.get("id") is not None:
                    found.append(int(torrent["id"]))
                break
    return found


def confirm_summary(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    grouped = []
    order = []
    titles_for = {}
    for item in items:
        action = str(item.get("action") or "").strip()
        title = str(item.get("title") or "Item")
        if action not in titles_for:
            titles_for[action] = []
            order.append(action)
        if title not in titles_for[action]:
            titles_for[action].append(title)
    for action in order:
        titles = titles_for[action]
        if not action:
            grouped.extend(titles)
        elif len(titles) == 1:
            grouped.append("%s: %s" % (titles[0], action))
        else:
            grouped.append("%s — %s" % (action.rstrip("."), ", ".join(titles)))
    return {
        "count": len(items),
        "bytes": sum(int(item.get("bytes") or 0) for item in items),
        "actions": grouped,
        "undo": "These fixes cannot be undone. No files are deleted.",
    }
_RELEASE_TAG_RE = re.compile(
    r"\b(2160p|1080p|720p|480p|4k|uhd|hdr10?\+?|sdr|dv|dolby|web[-.\s]?dl|webrip|bluray|bdrip|brrip|remux|rerip|proper|repack|h\.?264|h\.?265|x264|x265|hevc|av1|aac|ac3|dts[-.\s]?es|ddp?5\.1|ddp?7\.1|atmos|flac|stereo|imax|theatrical|extended|director'?s?\s*cut|unrated|amzn|nf|atvp|dsnp|ma|hmax|ip)\b.*",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def clean_lookup_term(title: str, year: int = 0, path: str = "") -> tuple:
    """Return (cleaned_title, year) suitable for Radarr/Sonarr lookup."""
    yr = int(year or 0) if str(year or "").isdigit() or (isinstance(year, int) and year > 0) else 0
    if yr < 1900 or yr > 2100:
        yr = 0
    raw = str(title or "").strip()
    if not raw and path:
        raw = os.path.splitext(os.path.basename(path))[0]
    if not yr and path:
        m = _YEAR_RE.search(os.path.basename(path))
        if m:
            yr = int(m.group(1))
    if not yr:
        m = _YEAR_RE.search(raw)
        if m:
            yr = int(m.group(1))
    cleaned = re.sub(r"[._]+", " ", raw)
    cleaned = _RELEASE_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\((19\d{2}|20\d{2})\)", "", cleaned)
    if yr:
        cleaned = re.sub(r"\b%d\b" % yr, "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—:()[]")
    return cleaned or raw, yr


def _poster_from_images(images) -> str:
    for img in images or []:
        if isinstance(img, dict) and img.get("coverType") == "poster":
            return str(img.get("remoteUrl") or img.get("url") or "")
    return ""


def _norm_lookup_title(text: str) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return match.norm_title(folded)


def _confident_movie_match(cleaned_title: str, year: int, candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    want = _norm_lookup_title(cleaned_title)
    if not want:
        return None
    hits = []
    for cand in candidates:
        if _norm_lookup_title(cand.get("title") or "") != want:
            continue
        cy = int(cand.get("year") or 0)
        if year and cy and abs(cy - year) > 1:
            continue
        hits.append(cand)
    if len(hits) == 1:
        return hits[0]
    if year and len(hits) > 1:
        exact = [c for c in hits if int(c.get("year") or 0) == year]
        if len(exact) == 1:
            return exact[0]
    return None


def _confident_tv_match(cleaned_title: str, year: int, candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    want = _norm_lookup_title(cleaned_title)
    if not want:
        return None
    try:
        want_year = int(year or 0)
    except (TypeError, ValueError):
        want_year = 0
    all_title_hits = [
        cand for cand in (candidates or [])
        if _norm_lookup_title(cand.get("title") or "") == want
    ]
    if len(all_title_hits) != 1:
        return None
    cand = all_title_hits[0]
    try:
        cy = int(cand.get("year") or 0)
    except (TypeError, ValueError):
        cy = 0
    if want_year and cy and abs(cy - want_year) > 1:
        return None
    return cand


def _rank_tv_candidates(cleaned_title: str, year: int, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    want = match.norm_title(cleaned_title)
    try:
        want_year = int(year or 0)
    except (TypeError, ValueError):
        want_year = 0
    ranked = []
    for idx, raw_cand in enumerate(candidates or []):
        cand = dict(raw_cand)
        cy = 0
        try:
            cy = int(cand.get("year") or 0)
        except (TypeError, ValueError):
            cy = 0
        cand["year"] = cy
        cand["title"] = _strip_trailing_year(cand.get("title") or "", cy)
        norm_title = match.norm_title(cand["title"])
        exact_title = bool(want and norm_title == want)
        if exact_title and want_year and cy == want_year:
            tier = 0
        elif exact_title and want_year and cy and abs(cy - want_year) <= 1:
            tier = 1
        elif exact_title:
            tier = 2
        elif want_year and cy == want_year:
            tier = 3
        else:
            tier = 4
        ranked.append((tier, idx, cand))
    ranked.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in ranked]


def _normalize_candidate_titles(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for raw_cand in candidates or []:
        cand = dict(raw_cand)
        try:
            cy = int(cand.get("year") or 0)
        except (TypeError, ValueError):
            cy = 0
        cand["year"] = cy
        cand["title"] = _strip_trailing_year(cand.get("title") or "", cy)
        out.append(cand)
    return out


def lookup_candidates(cfg: Config, item: Dict[str, Any], query: str = "", fixture: bool = False) -> Dict[str, Any]:
    """Look up Radarr movie or Sonarr series candidates for a warned Library fixes item."""
    is_tv = item.get("media") == "tv"
    cleaned, yr = clean_lookup_term(
        query or item.get("title") or "",
        0 if query else int(item.get("year") or 0),
        "" if query else str(item.get("path") or ""),
    )
    term = ("%s %d" % (cleaned, yr)).strip() if (yr and not query) else cleaned
    if fixture:
        cands = list(item.get("candidates") or [])
        if query:
            q_low = query.lower()
            if not cands and "rots" not in q_low and "kifo" not in q_low:
                cands = [{"tmdb_id": "1895", "title": query.strip().title(), "year": yr or 2005, "poster": "", "overview": ""}]
        cands = _rank_tv_candidates(cleaned, yr, cands) if is_tv else _normalize_candidate_titles(cands)
        confident = None if is_tv else _confident_movie_match(cleaned, yr, cands)
        return {"query": term, "media": "tv" if is_tv else "movie", "candidates": cands[:6], "confident": confident}

    if is_tv:
        sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
        raw = sonarr.lookup(term) if term else []
        cands = []
        for row in raw[:12]:
            tvdb_id = row.get("tvdbId")
            if not tvdb_id:
                continue
            row_year = int(row.get("year") or 0)
            cands.append({
                "tvdb_id": str(tvdb_id),
                "title": _strip_trailing_year(str(row.get("title") or ""), row_year),
                "year": row_year,
                "network": str(row.get("network") or ""),
                "poster": _poster_from_images(row.get("images")),
                "overview": str(row.get("overview") or "")[:180],
            })
        cands = _rank_tv_candidates(cleaned, yr, cands)
        confident = _confident_tv_match(cleaned, yr, cands)
        return {"query": term, "media": "tv", "candidates": cands[:6], "confident": confident, "tv_checked": True}

    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
    imdb_id = ""
    if not query:
        imdb_id = match.guids_from_metadata(item).get("imdb") or ""
    if imdb_id:
        imdb_rows = radarr.lookup("imdb:%s" % imdb_id) or []
        for row in imdb_rows:
            tmdb_id = row.get("tmdbId")
            row_imdb = str(row.get("imdbId") or "").lower()
            if tmdb_id and row_imdb == imdb_id.lower():
                row_year = int(row.get("year") or 0)
                cand = {
                    "tmdb_id": str(tmdb_id),
                    "title": _strip_trailing_year(str(row.get("title") or ""), row_year),
                    "year": row_year,
                    "poster": _poster_from_images(row.get("images")),
                    "overview": str(row.get("overview") or "")[:180],
                }
                return {
                    "query": "imdb:%s" % imdb_id,
                    "media": "movie",
                    "candidates": [cand],
                    "confident": cand,
                    "imdb_checked": True,
                }
    raw = radarr.lookup(term) if term else []
    if not raw and yr and cleaned != term:
        raw = radarr.lookup(cleaned)
    cands = []
    for row in raw[:8]:
        tmdb_id = row.get("tmdbId")
        if not tmdb_id:
            continue
        row_year = int(row.get("year") or 0)
        cands.append({
            "tmdb_id": str(tmdb_id),
            "title": _strip_trailing_year(str(row.get("title") or ""), row_year),
            "year": row_year,
            "poster": _poster_from_images(row.get("images")),
            "overview": str(row.get("overview") or "")[:180],
        })
    confident = _confident_movie_match(cleaned, yr, cands)
    return {
        "query": term,
        "media": "movie",
        "candidates": cands[:6],
        "confident": confident,
        "imdb_checked": True,
    }


def enrich_warnings(cfg: Config, store, found: Dict[str, Any], max_lookups: int = 60,
                    max_seconds: float = 30.0) -> Dict[str, Any]:
    """Resolve missing-TMDb and title-only warnings using Radarr/Sonarr lookup (cached in store)."""
    if cfg is None:
        return found
    cache = store.fix_lookup_cache() if store is not None else {}
    now = int(time.time())
    deadline = time.monotonic() + float(max_seconds)
    dirty = False
    lookups = 0
    for group in found.get("groups") or []:
        for item in group.get("items") or []:
            warning = str(item.get("warning") or "")
            if not warning:
                continue
            item_id = str(item.get("id") or "")
            is_movie_no_tmdb = item.get("media") != "tv" and "no TMDb id" in warning
            is_tv_title_only = item.get("media") == "tv" and "Matched by title only" in warning
            if not is_movie_no_tmdb and not is_tv_title_only:
                continue
            has_imdb = bool(is_movie_no_tmdb and match.guids_from_metadata(item).get("imdb"))
            cached = cache.get(item_id)
            cache_fresh = bool(cached and (now - int(cached.get("ts") or 0)) < 7 * 86400)
            if cache_fresh and has_imdb and not cached.get("imdb_checked"):
                cache_fresh = False
            if cache_fresh:
                res = cached
            elif lookups < max_lookups and time.monotonic() < deadline:
                try:
                    res = lookup_candidates(cfg, item)
                    res["ts"] = now
                    cache[item_id] = res
                    dirty = True
                    lookups += 1
                except Exception:
                    continue
            else:
                continue
            cands = list(res.get("candidates") or [])
            confident = res.get("confident")
            if item.get("media") == "tv":
                cleaned, yr = clean_lookup_term(
                    item.get("title") or "",
                    int(item.get("year") or 0),
                    str(item.get("path") or ""),
                )
                cands = _rank_tv_candidates(cleaned, yr, cands)
                if cache_fresh and not res.get("tv_checked") and cands:
                    confident = _confident_tv_match(cleaned, yr, cands)
            else:
                cands = _normalize_candidate_titles(cands)
            if confident and isinstance(confident, dict):
                confident = _normalize_candidate_titles([confident])[0]
            if is_movie_no_tmdb:
                if confident and confident.get("tmdb_id"):
                    item["tmdb_id"] = str(confident["tmdb_id"])
                    item["warning"] = ""
                    item["ambiguous"] = False
                    item["selectable"] = True
                    item["warning_kind"] = ""
                    item["needs_decision"] = False
                    item["auto_matched"] = True
                elif cands:
                    item["candidates"] = cands[:5]
                    item["warning_kind"] = "choose_movie"
                    item["needs_decision"] = False
                else:
                    item["candidates"] = []
                    item["warning_kind"] = "no_match"
                    item["needs_decision"] = True
            elif is_tv_title_only:
                if confident and confident.get("tvdb_id"):
                    item["tvdb_id"] = str(confident["tvdb_id"])
                    item["warning"] = ""
                    item["ambiguous"] = False
                    item["selectable"] = True
                    item["warning_kind"] = ""
                    item["needs_decision"] = False
                    item["auto_matched"] = True
                elif cands:
                    item["candidates"] = cands[:5]
                    item["warning_kind"] = "confirm_show"
                    item["needs_decision"] = False
                else:
                    item["candidates"] = []
                    item["warning_kind"] = "no_match"
                    item["needs_decision"] = True
    if dirty and store is not None:
        try:
            store.save_fix_lookup_cache(cache)
        except Exception:
            pass
    found["fixable"] = sum(
        1 for g in found.get("groups") or []
        for it in g.get("items") or []
        if it.get("selectable")
    )
    return found


def classify_item_warning(item: Dict[str, Any]) -> None:
    """Ensure warning_kind and needs_decision are set even on pre-enriched snapshots."""
    if item.get("warning_kind"):
        if item.get("warning_kind") == "unscannable_tv":
            item["selectable"] = True
            item["ambiguous"] = False
            item.setdefault("needs_decision", False)
        return
    warning = str(item.get("warning") or "")
    if not warning:
        item["warning_kind"] = ""
        item.setdefault("needs_decision", False)
        return
    if item.get("media") == "tv" and "Matched by title only" in warning:
        item["warning_kind"] = "confirm_show"
        item.setdefault("needs_decision", False)
    elif item.get("media") != "tv" and "no TMDb id" in warning:
        item["warning_kind"] = "choose_movie"
        item.setdefault("needs_decision", False)
    elif item.get("media") == "tv" and ("SxxExx" in warning or "TV scanner skips" in warning):
        item["warning_kind"] = "unscannable_tv"
        item["selectable"] = True
        item["ambiguous"] = False
        item.setdefault("needs_decision", False)
    else:
        item["warning_kind"] = "review"
        item.setdefault("needs_decision", False)


def apply_user_state(found: Dict[str, Any], resolved_ids: set, matches: Dict[str, Dict[str, Any]],
                     ignored: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Filter resolved & ignored items, apply saved matches, and update group labels/counts."""
    out = dict(found or {})
    groups = []
    ignored_list = []
    total_count = 0
    total_fixable = 0
    total_bytes = 0
    seen_ignored = set()
    for group in out.get("groups") or []:
        key = group.get("key") or ""
        active_items = []
        decision_items = []
        all_items = []
        for raw in group.get("items") or []:
            item = dict(raw)
            item_id = str(item.get("id") or "")
            if item_id in resolved_ids:
                continue
            if item_id in ignored:
                seen_ignored.add(item_id)
                meta = dict(ignored[item_id])
                meta.setdefault("id", item_id)
                meta.setdefault("title", item.get("title") or "")
                meta.setdefault("year", item.get("year") or 0)
                meta.setdefault("path", item.get("path") or "")
                meta.setdefault("group", key)
                meta.setdefault("group_label", GROUP_LABEL.get(key, group.get("label") or key))
                ignored_list.append(meta)
                continue
            saved_match = matches.get(item_id)
            if saved_match:
                if saved_match.get("tmdb_id"):
                    item["tmdb_id"] = str(saved_match["tmdb_id"])
                if saved_match.get("tvdb_id"):
                    item["tvdb_id"] = str(saved_match["tvdb_id"])
                if saved_match.get("title"):
                    item["matched_title"] = str(saved_match["title"])
                if saved_match.get("year"):
                    item["matched_year"] = int(saved_match["year"] or 0)
                item["warning"] = ""
                item["ambiguous"] = False
                item["selectable"] = True
                item["warning_kind"] = ""
                item["needs_decision"] = False
            else:
                classify_item_warning(item)
            all_items.append(item)
            if item.get("needs_decision"):
                decision_items.append(item)
            else:
                active_items.append(item)
        g_bytes = sum(int(i.get("bytes") or 0) for i in all_items)
        g_fixable = sum(1 for i in all_items if i.get("selectable"))
        total_count += len(all_items)
        total_fixable += g_fixable
        total_bytes += g_bytes
        g_copy = dict(group)
        g_copy["label"] = GROUP_LABEL.get(key, g_copy.get("label") or key)
        g_copy["help"] = GROUP_HELP.get(key, g_copy.get("help") or "")
        g_copy["items"] = all_items
        g_copy["active_items"] = active_items
        g_copy["decision_items"] = decision_items
        g_copy["count"] = len(all_items)
        g_copy["fixable"] = g_fixable
        g_copy["bytes"] = g_bytes
        groups.append(g_copy)
    for item_id, meta in (ignored or {}).items():
        if item_id not in seen_ignored:
            row = dict(meta)
            row.setdefault("id", item_id)
            row.setdefault("group_label", GROUP_LABEL.get(row.get("group") or "", row.get("group") or ""))
            ignored_list.append(row)
    out["groups"] = groups
    out["count"] = total_count
    out["fixable"] = total_fixable
    out["bytes"] = total_bytes
    out["ignored"] = ignored_list
    return out
