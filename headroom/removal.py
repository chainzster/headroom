"""Plan and carry out a library removal.

A plan is a dry run: it names the Radarr, Sonarr and Transmission actions
without changing anything. Execute repeats that plan against the services.
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("headroom.removal")
from typing import Any, Dict, List, Optional

import os

from . import library, localdb, match, plex, space, transmission
from .config import Config
from .preview import model
from .radarr import Radarr
from .servarr import ServiceError
from .sonarr import Sonarr


class RemovalError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        self.status = status
        super().__init__(message)


def _entries() -> Dict[str, Dict]:
    rows = {entry["id"]: entry for entry in model.library_entries()}
    saved_look = (model.page_data().get("look") or {})
    built_look = model.build_look(list(rows.values()))
    dup_items = list(((saved_look.get("duplicates") or {}).get("items") or []))
    dup_items.extend(((built_look.get("duplicates") or {}).get("items") or []))
    for item in dup_items:
        ident = str(item.get("id") or "")
        if not ident or ident in rows:
            continue
        rows[ident] = {
            "id": ident, "kind": "movie", "title": item.get("title") or "Copy",
            "bytes": int(item.get("bytes") or 0),
            "files": list(item.get("files") or ([item.get("path")] if item.get("path") else [])),
            "manager": "Plex", "kept": False, "media": item.get("media") or "",
            "kept_path": item.get("kept_path") or "",
            "kept_label": item.get("kept_label") or "",
            "section_id": item.get("section_id") or "",
        }
    return rows


def _season_map(entry: Dict) -> Dict[str, Dict]:
    return {season["id"]: season for season in entry.get("seasons") or []}


def _season_no(row: Dict) -> Optional[int]:
    val = row.get("seasonNumber")
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _canon(path: str) -> str:
    if not path:
        return ""
    return os.path.realpath(os.path.expanduser(str(path)))


def normalise_selection(raw: Any) -> List[Dict]:
    if not isinstance(raw, list) or not raw:
        raise RemovalError("Select at least one item")
    merged: Dict[str, List[str]] = {}
    order: List[str] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("id"):
            raise RemovalError("Each item needs an id")
        seasons = item.get("seasons") or []
        if seasons and not isinstance(seasons, list):
            raise RemovalError("seasons must be a list")
        ident = str(item["id"])
        clean_seasons = list(dict.fromkeys(str(s) for s in seasons))
        if ident not in merged:
            merged[ident] = clean_seasons
            order.append(ident)
        else:
            existing = merged[ident]
            for sid in clean_seasons:
                if sid not in existing:
                    existing.append(sid)
    return [{"id": ident, "seasons": merged[ident]} for ident in order]


def plan(cfg: Config, selection: List[Dict], store=None) -> Dict:
    selection = normalise_selection(selection)
    entries = {k: dict(v) for k, v in _entries().items()}
    library.apply_keeps(list(entries.values()), library.load_keeps(cfg, store) or [])
    items = []
    bytes_total = 0
    actions = []
    for chosen in selection:
        entry = entries.get(chosen["id"])
        if entry is None:
            raise RemovalError("Unknown item %s" % chosen["id"])
        if entry.get("kept"):
            raise RemovalError("%s is on the keep list" % entry["title"])
        if entry["kind"] == "show" and str(entry["id"]).startswith(("plex-show-", "disk-show-")):
            files = _plex_files(entry, store, tv=True)
            items.append({
                "id": entry["id"], "kind": "movie", "handler": "plex", "title": entry["title"],
                "bytes": entry["bytes"], "seasons": [],
                "whole": True, "torrent": False, "files": files,
                "section_id": str(entry.get("section_id") or ""), "media": "tv",
            })
            bytes_total += int(entry["bytes"])
            actions.append({
                "service": "Plex",
                "action": "delete files",
                "title": entry["title"],
                "detail": "Delete from disk and refresh Plex.",
            })
        elif entry["kind"] == "movie" and (
                entry.get("manager") == "Plex" or str(entry["id"]).startswith(("plex-", "disk-", "copy-", "tvcopy-"))):
            files = _plex_files(entry, store, tv=str(entry.get("id") or "").startswith("tvcopy-") or entry.get("media") == "tv")
            items.append({
                "id": entry["id"], "kind": "movie", "handler": "plex", "title": entry["title"],
                "bytes": entry["bytes"], "seasons": [],
                "whole": True, "torrent": False, "files": files,
                "section_id": str(entry.get("section_id") or ""),
                "kept_path": entry.get("kept_path") or "",
                "kept_label": entry.get("kept_label") or "",
                "media": entry.get("media") or "",
            })
            bytes_total += int(entry["bytes"])
            actions.append({
                "service": "Plex",
                "action": "delete files",
                "title": entry["title"],
                "detail": "Delete from disk and refresh Plex.",
            })
        elif entry["kind"] == "movie":
            items.append({
                "id": entry["id"], "kind": "movie", "handler": "radarr", "title": entry["title"],
                "bytes": entry["bytes"], "seasons": [],
                "whole": True, "torrent": bool(entry.get("torrent")),
            })
            bytes_total += int(entry["bytes"])
            actions.append({
                "service": "Radarr",
                "action": "delete movie",
                "title": entry["title"],
                "detail": "Remove from Radarr and delete the file. Radarr won’t add this movie again automatically.",
            })
        elif entry["kind"] == "show":
            seasons = _season_map(entry)
            wanted = list(dict.fromkeys(
                chosen["seasons"] or [s["id"] for s in entry.get("seasons") or [] if s.get("default")]
            ))
            picked = []
            for season_id in wanted:
                season = seasons.get(season_id)
                if season is None:
                    raise RemovalError("Unknown season %s" % season_id)
                picked.append(season)
            if not picked:
                raise RemovalError("Select at least one season of %s" % entry["title"])
            picked_ids = {s["id"] for s in picked}
            whole = picked_ids == set(seasons.keys()) and len(seasons) > 0
            if whole and entry.get("total_seasons") and int(entry["total_seasons"]) > len(seasons):
                whole = False
            size = sum(int(s["bytes"]) for s in picked)
            items.append({
                "id": entry["id"], "kind": "show",
                "handler": "sonarr_series" if whole else "sonarr_seasons",
                "title": entry["title"],
                "bytes": size, "whole": whole,
                "seasons": [{"id": s["id"], "number": s["number"], "bytes": s["bytes"],
                             "role": s.get("role")} for s in picked],
                "torrent": any(s.get("torrent") for s in picked),
            })
            bytes_total += size
            if whole:
                actions.append({
                    "service": "Sonarr",
                    "action": "delete series",
                    "title": entry["title"],
                    "detail": "Remove from Sonarr and delete all episodes. Sonarr won’t add this show again automatically.",
                })
            else:
                actions.append({
                    "service": "Sonarr",
                    "action": "delete seasons",
                    "title": entry["title"],
                    "detail": "Delete the selected episodes and stop Sonarr from downloading them again. Other seasons stay as they are.",
                })
        else:
            raise RemovalError("Unknown item %s" % chosen["id"])

    torrent_map = _torrent_hashes_by_item(cfg, items, store)
    torrent_ids: List[str] = []
    for item in items:
        item["torrents"] = torrent_map.get(item["id"], [])
        for h in item["torrents"]:
            if h not in torrent_ids:
                torrent_ids.append(h)
    if torrent_ids:
        actions.append({
            "service": "Transmission",
            "action": "remove torrents",
            "title": "",
            "detail": "Remove %d torrent%s and their downloaded files from Transmission." % (
                len(torrent_ids), "" if len(torrent_ids) == 1 else "s"),
        })
    return {
        "items": items,
        "bytes": bytes_total,
        "count": len(items),
        "actions": actions,
        "torrents": torrent_ids,
        "fixture": library.source_of(cfg) == "fixture",
    }


def _sync_after_delete(cfg: Config, store) -> None:
    try:
        library.sync(cfg, store, full=False, force=True)
    except Exception:
        pass


def execute(cfg: Config, selection: List[Dict], store=None) -> Dict:
    planned = plan(cfg, selection, store)
    if library.source_of(cfg) == "fixture":
        now_ts = int(time.time())
        with _FIXTURE_LOCK:
            _FIXTURE_REMOVED.update(item["id"] for item in planned["items"])
            for item in planned["items"]:
                _FIXTURE_RECLAIM_LOG.append({
                    "id": item["id"],
                    "title": item["title"],
                    "kind": item.get("kind") or "movie",
                    "bytes": int(item.get("bytes") or 0),
                    "action": item.get("handler") or item.get("kind") or "delete",
                    "seasons": len(item.get("seasons") or []),
                    "ts": now_ts,
                })
                for season in item.get("seasons") or []:
                    _FIXTURE_REMOVED.add(season["id"])
        return {"ok": True, "bytes": planned["bytes"], "count": planned["count"],
                "deleted": [item["id"] for item in planned["items"]],
                "results": [{"id": item["id"], "title": item["title"], "ok": True}
                            for item in planned["items"]],
                "fixture": True}

    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    done = []
    failed_ids = set()
    results = []
    freed = 0
    for item in planned["items"]:
        handler = item.get("handler")
        try:
            removed_any = True
            if handler == "plex" or (not handler and item["kind"] == "movie" and str(item["id"]).startswith(("plex-", "disk-", "copy-", "tvcopy-"))):
                removed_any = _delete_plex_movie(cfg, store, item)
            elif handler == "radarr" or (not handler and item["kind"] == "movie"):
                movie_id = int(item["id"].split("-", 1)[1])
                radarr.delete_movie(movie_id)
                _refresh_plex_async(cfg, media_type="movie")
            elif handler == "sonarr_series" or (not handler and item["whole"]):
                series_id = int(item["id"].split("-", 1)[1])
                sonarr.delete_series(series_id)
                _refresh_plex_async(cfg, media_type="show")
            else:
                series_id = int(item["id"].split("-", 1)[1])
                _delete_seasons(sonarr, {}, series_id, item["seasons"])
                _refresh_plex_async(cfg, media_type="show")
            done.append(item["id"])
            if removed_any:
                freed += int(item["bytes"])
                if store is not None:
                    try:
                        log_ts = int(time.time())
                        svc_map: Dict[str, Dict[str, Any]] = {}
                        if handler == "plex" or (not handler and item["kind"] == "movie" and str(item["id"]).startswith(("plex-", "disk-", "copy-", "tvcopy-"))):
                            svc_map["filesystem"] = {"status": "updated", "detail": "Deleted file from disk", "ts": log_ts}
                        elif handler == "radarr" or (not handler and item["kind"] == "movie"):
                            svc_map["radarr"] = {"status": "updated", "detail": "Deleted movie and files", "ts": log_ts}
                        elif handler == "sonarr_series" or (not handler and item["whole"]):
                            svc_map["sonarr"] = {"status": "updated", "detail": "Deleted series and files", "ts": log_ts}
                        else:
                            n_seasons = len(item.get("seasons") or [])
                            svc_map["sonarr"] = {
                                "status": "updated",
                                "detail": "Deleted %d season%s and files" % (n_seasons, "" if n_seasons == 1 else "s"),
                                "ts": log_ts,
                            }
                        if item.get("torrents") and getattr(cfg, "tr_enabled", False):
                            svc_map["transmission"] = {"status": "updated", "detail": "Removed associated torrent(s)", "ts": log_ts}
                        if getattr(cfg, "plex_url", "") or (getattr(cfg, "plex_token", "") or "").strip():
                            svc_map["plex"] = {"status": "updated", "detail": "Library refreshed and trash emptied", "ts": log_ts}
                        else:
                            svc_map["plex"] = {"status": "unchanged", "detail": "Plex not configured", "ts": log_ts}
                        svc_map["headroom"] = {"status": "updated", "detail": "Removed from library view", "ts": log_ts}
                        store.add_reclaim_log({
                            "id": item["id"],
                            "title": item["title"],
                            "kind": item.get("kind") or "movie",
                            "bytes": int(item.get("bytes") or 0),
                            "action": item.get("handler") or item.get("kind") or "delete",
                            "seasons": len(item.get("seasons") or []),
                            "path": str(item.get("path") or ""),
                            "quality": str(item.get("quality") or ""),
                            "codec": str(item.get("codec") or ""),
                            "year": item.get("year"),
                            "services": svc_map,
                            "ts": log_ts,
                        })
                    except Exception:
                        log.warning("Could not record reclaim log for %s", item.get("id"))
            results.append({"id": item["id"], "title": item["title"], "ok": True})
        except (ServiceError, RemovalError, OSError) as exc:
            failed_ids.add(item["id"])
            results.append({"id": item["id"], "title": item["title"], "ok": False,
                            "error": str(exc)})
    # Only remove torrents belonging exclusively to succeeded items (never failed items).
    failed_torrents = set()
    for item in planned["items"]:
        if item["id"] in failed_ids:
            failed_torrents.update(item.get("torrents") or [])
    torrents_to_remove: List[str] = []
    for item in planned["items"]:
        if item["id"] in done:
            for h in item.get("torrents") or []:
                if h and h not in failed_torrents and h not in torrents_to_remove:
                    torrents_to_remove.append(h)
    if torrents_to_remove:
        try:
            client = library._torrent_client(cfg)
            if client is None:
                raise RemovalError("Transmission is not configured, so the torrent was left in place", 502)
            transmission.remove_torrents(client, torrents_to_remove, delete_data=True)
        except (transmission.TransmissionError, RemovalError) as exc:
            results.append({"id": "", "title": "Transmission", "ok": False, "error": str(exc)})
    if done:
        done_set = set(done)
        prune_whole = []
        prune_seasons = []
        for item in planned["items"]:
            if item["id"] not in done_set:
                continue
            if item.get("handler") == "sonarr_seasons" or (item.get("kind") == "show" and not item.get("whole")):
                prune_seasons.extend(str(s.get("id") or "") for s in (item.get("seasons") or []) if s.get("id"))
            else:
                prune_whole.append(item["id"])
        library.prune_deleted(store, prune_whole, season_ids=prune_seasons)
    library.invalidate()
    if store is not None:
        threading.Thread(target=_sync_after_delete, args=(cfg, store),
                         name="library-after-delete", daemon=True).start()
    failed = [row for row in results if not row["ok"]]
    return {"ok": not failed, "bytes": freed, "count": len(done),
            "deleted": done, "results": results, "fixture": False}


def _plex_files(entry: Dict, store=None, tv: bool = False) -> List[str]:
    files = [str(path) for path in (entry.get("files") or []) if path]
    roots = _movie_roots(store)
    if tv or str(entry.get("id") or "").startswith(("tvcopy-", "plex-show-", "disk-show-")) or entry.get("media") == "tv":
        roots = roots + _tv_roots(store)
    if not files:
        raise RemovalError("%s is listed, but its files are outside the library folders" % entry["title"])
    # Sample data has no library roots. Live deletes still refuse a path outside them.
    if not roots:
        if model._RUNTIME.get("live"):
            raise RemovalError("%s is listed, but its files are outside the library folders" % entry["title"])
        return files
    if not space.paths_under(files, roots):
        raise RemovalError("%s is listed, but its files are outside the library folders" % entry["title"])
    return files


def _space_roots(store) -> Dict[str, List[str]]:
    try:
        view_roots = (model.page_data().get("space_roots") or {})
        if isinstance(view_roots, dict) and view_roots:
            return view_roots
    except Exception:
        pass
    if store is not None:
        meta = store.library_meta() if hasattr(store, "library_meta") else None
        view_roots = (((meta or {}).get("view") or {}).get("space_roots") or {})
        if isinstance(view_roots, dict) and view_roots:
            return view_roots
        state = store.library_state() if hasattr(store, "library_state") else None
        space_view = ((state or {}).get("payloads") or {}).get("space.json") or {}
        roots = space_view.get("roots") or {}
        if isinstance(roots, dict):
            return roots
    return {}


def _movie_roots(store) -> List[str]:
    roots = (_space_roots(store).get("movies") or [])
    return [str(root) for root in roots if root]


def _tv_roots(store) -> List[str]:
    roots = (_space_roots(store).get("tv") or [])
    return [str(root) for root in roots if root]


def _safe_unlink(path: str, roots: List[str], label: str = "movie") -> Optional[str]:
    """Delete a file or symlink safely without following symlinks to their targets."""
    if os.path.islink(path):
        parent = os.path.dirname(path)
        if not space.paths_under([parent], roots):
            raise RemovalError("Refusing to delete a file outside the %s folders" % label, 409)
        os.unlink(path)
        return os.path.realpath(parent)
    real = os.path.realpath(path)
    if not space.paths_under([real], roots):
        raise RemovalError("Refusing to delete a file outside the %s folders" % label, 409)
    if os.path.isfile(real):
        os.remove(real)
    return os.path.dirname(real)


def _refresh_plex_async(cfg: Config, section: str = "", media_type: str = "", path: str = "") -> None:
    def _run() -> None:
        try:
            from . import fixes
            server_url, token = fixes.plex_access(cfg)
            if server_url and token:
                plex.safe_refresh_and_empty_trash(
                    server_url, token, media_type=media_type, folder=path, section_id=section)
        except Exception as exc:
            log.warning("Plex refresh failed after delete: %s", exc)

    threading.Thread(target=_run, name="plex-refresh-after-delete", daemon=True).start()


def _delete_plex_movie(cfg: Config, store, item: Dict) -> bool:
    roots = _movie_roots(store)
    if str(item.get("id") or "").startswith(("tvcopy-", "plex-show-", "disk-show-")) or item.get("media") == "tv":
        roots = roots + _tv_roots(store)
    roots_real = {os.path.realpath(root) for root in roots if root}
    removed_any = False
    for path in item.get("files") or []:
        existed = os.path.lexists(path)
        folder = _safe_unlink(path, roots, "movie")
        if existed:
            removed_any = True
        # Never remove a library root, even when the last loose file in it is gone.
        if (folder and folder not in roots_real and space.paths_under([folder], roots)
                and os.path.isdir(folder)):
            try:
                if not os.listdir(folder):
                    os.rmdir(folder)
            except OSError:
                pass
    section = str(item.get("section_id") or "")
    if section and removed_any:
        _refresh_plex_async(cfg, section)
    return removed_any


def _delete_seasons(sonarr: Sonarr, index: Dict, series_id: int, seasons: List[Dict]) -> None:
    series = sonarr.series_one(series_id)
    wanted = {int(season["number"]) for season in seasons}
    changed = False
    for season in series.get("seasons") or []:
        number = _season_no(season)
        if number is not None and number in wanted and season.get("monitored"):
            season["monitored"] = False
            changed = True
    if changed:
        sonarr.update_series(series)
    files = _episode_files(sonarr, series_id)
    try:
        for episode in files:
            number = _season_no(episode)
            if number is not None and number in wanted and episode.get("id") is not None:
                sonarr.delete_episode_file(int(episode["id"]))
    finally:
        with _EPISODE_LOCK:
            _EPISODE_CACHE.pop(int(series_id), None)


def _torrent_owns_only(torrent: Dict, target_paths: set) -> bool:
    """Return True only when every file owned by this torrent is in target_paths."""
    t_files = [_canon(p) for p in (torrent.get("files") or []) if p]
    if t_files:
        return all(p in target_paths for p in t_files)
    t_paths = [_canon(p) for p in (torrent.get("paths") or []) if p]
    if not t_paths:
        return False
    return all(p in target_paths for p in t_paths)


def _torrent_hashes_by_item(cfg: Config, items: List[Dict], store=None) -> Dict[str, List[str]]:
    if library.source_of(cfg) == "fixture" or not cfg.tr_enabled:
        return {}
    client = library._torrent_client(cfg)
    if client is None:
        return {}
    try:
        torrents = transmission.list_torrents(client)
    except transmission.TransmissionError:
        return {}
    if not torrents:
        return {}
    try:
        index = library.cached_index(cfg, store)
    except library.LibraryError:
        index = {}
    sonarr = None
    out: Dict[str, List[str]] = {}
    for item in items:
        item_paths: set = set()
        item_hashes: set = set()
        item_id = str(item["id"])
        is_copy = item_id.startswith(("copy-", "tvcopy-"))
        if item["kind"] == "movie" and item_id.startswith(("plex-", "disk-", "copy-", "tvcopy-")):
            for p in item.get("files") or []:
                c = _canon(p)
                if c:
                    item_paths.add(c)
        elif item["kind"] == "movie":
            movie = (index.get("movies") or {}).get(int(item_id.split("-", 1)[1])) or {}
            mf_path = ((movie.get("movieFile") or {}).get("path")) or ""
            if mf_path:
                item_paths.add(_canon(mf_path))
            folder = _canon(movie.get("path") or "")
            if folder and len((index.get("movies") or {})) >= 0:
                # Only treat movie folder as owned if no other movie shares it.
                shared = sum(
                    1 for other in (index.get("movies") or {}).values()
                    if _canon(other.get("path") or "") == folder
                )
                if shared <= 1 and mf_path:
                    item_paths.add(folder)
            info = ((movie.get("movieFile") or {}).get("downloadId")
                    or movie.get("downloadId") or "")
            if info:
                item_hashes.add(str(info).lower())
        else:
            series_id = int(item_id.split("-", 1)[1])
            wanted = {int(season["number"]) for season in item.get("seasons") or []}
            if sonarr is None:
                sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
            try:
                ep_files = _episode_files(sonarr, series_id)
            except ServiceError:
                ep_files = []
            for episode in ep_files:
                number = _season_no(episode)
                if number is not None and number in wanted:
                    c = _canon(episode.get("path") or "")
                    if c:
                        item_paths.add(c)
        matched: List[str] = []
        for torrent in torrents:
            t_hash = (torrent.get("hash") or "").lower()
            if not t_hash:
                continue
            if item_hashes and t_hash in item_hashes and not is_copy:
                # For single-season delete, ensure the torrent isn't a larger multi-season pack.
                if item["kind"] == "movie" or item.get("whole") or _torrent_owns_only(torrent, item_paths):
                    if t_hash not in matched:
                        matched.append(t_hash)
                    continue
            if item_paths and _torrent_owns_only(torrent, item_paths):
                if t_hash not in matched:
                    matched.append(t_hash)
        if matched:
            out[item_id] = matched
    return out


def _torrent_ids(cfg: Config, items: List[Dict], store=None) -> List[str]:
    found: List[str] = []
    for hashes in _torrent_hashes_by_item(cfg, items, store).values():
        for h in hashes:
            if h not in found:
                found.append(h)
    return found


_EPISODE_LOCK = threading.Lock()
_EPISODE_CACHE = {}  # type: Dict[int, tuple]


def _episode_files(sonarr: Sonarr, series_id: int) -> List[Dict]:
    key = int(series_id)
    with _EPISODE_LOCK:
        cached = _EPISODE_CACHE.get(key)
        if cached and time.time() - cached[0] < 120:
            return list(cached[1])
    files = sonarr.episode_files(key)
    with _EPISODE_LOCK:
        _EPISODE_CACHE[key] = (time.time(), list(files))
    return files


_FIXTURE_LOCK = threading.Lock()
_FIXTURE_REMOVED = set()  # type: set
_FIXTURE_RECLAIM_LOG: List[Dict] = []


def _partial_index(cfg: Config, store=None) -> Dict[str, Dict]:
    if library.source_of(cfg) == "live" and store is not None:
        items = []
        try:
            items = list(((model.page_data().get("look") or {}).get("incomplete") or {}).get("items") or [])
        except Exception:
            items = []
        if not items:
            view = (store.library_meta() or {}).get("view") or {}
            items = list(((view.get("look") or {}).get("incomplete") or {}).get("items") or [])
        if not items:
            payloads = (store.library_state() or {}).get("payloads") or {}
            stored = payloads.get("look.json") or {}
            items = list(stored.get("incomplete") or [])
    else:
        model_look = model.build_look()
        items = list((model_look.get("incomplete") or {}).get("items") or [])
    return {str(item.get("id")): item for item in items if item.get("id")}


def plan_partials(cfg: Config, raw_ids: Any, store=None) -> Dict:
    if not isinstance(raw_ids, list) or not raw_ids:
        raise RemovalError("Select at least one file")
    index = _partial_index(cfg, store)
    items = []
    total = 0
    seen_ids = set()
    with _FIXTURE_LOCK:
        removed_snapshot = set(_FIXTURE_REMOVED)
    for raw in raw_ids:
        rid = str(raw)
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        item = index.get(rid)
        if item is None or rid in removed_snapshot:
            raise RemovalError("Unknown leftover file")
        items.append({
            "id": item["id"], "name": item.get("name") or item.get("path"),
            "path": item.get("path") or "", "bytes": int(item.get("bytes") or 0),
        })
        total += int(item.get("bytes") or 0)
    return {
        "items": items, "bytes": total, "count": len(items),
        "actions": [{"service": "Files", "action": "delete",
                     "detail": "Delete leftover partial downloads. Active torrents are left alone."}],
        "fixture": library.source_of(cfg) == "fixture",
    }


def delete_partials(cfg: Config, raw_ids: Any, store=None) -> Dict:
    planned = plan_partials(cfg, raw_ids, store)
    if library.source_of(cfg) == "fixture":
        now_ts = int(time.time())
        with _FIXTURE_LOCK:
            _FIXTURE_REMOVED.update(item["id"] for item in planned["items"])
            for item in planned["items"]:
                _FIXTURE_RECLAIM_LOG.append({
                    "id": item["id"],
                    "title": item.get("name") or item["id"],
                    "kind": "incomplete",
                    "bytes": int(item.get("bytes") or 0),
                    "action": "delete_partial",
                    "seasons": 0,
                    "ts": now_ts,
                })
        return {"ok": True, "bytes": planned["bytes"], "count": planned["count"], "fixture": True}
    roots = _partial_roots(cfg, store)
    # Fail closed if Transmission is enabled and cannot be queried.
    if cfg.tr_enabled:
        client = library._torrent_client(cfg)
        if client is None:
            raise RemovalError("Cannot verify active downloads while Transmission is unconfigured", 503)
        try:
            rows = transmission.list_torrents(client)
            active = library._claimed_download_paths(rows)
        except transmission.TransmissionError as exc:
            raise RemovalError("Cannot verify active downloads while Transmission is unreachable: %s" % exc, 503)
    else:
        active = []
    deleted = []
    freed = 0
    for item in planned["items"]:
        raw_path = item["path"]
        name = os.path.basename(raw_path).lower()
        if not (name.endswith(".part") or name.endswith(".cyberducksegment")):
            raise RemovalError("Refusing to delete a file that is not a partial download", 409)
        if not roots or not space.paths_under([os.path.dirname(raw_path) if os.path.islink(raw_path) else raw_path], roots):
            raise RemovalError("Refusing to delete a file outside the download folders", 409)
        real = os.path.realpath(raw_path)
        if library._path_claimed(raw_path, active) or library._path_claimed(real, active):
            raise RemovalError("%s is still downloading" % item["name"], 409)
        existed = os.path.lexists(raw_path)
        _safe_unlink(raw_path, roots, "download")
        deleted.append(item["id"])
        if existed:
            freed += int(item.get("bytes") or 0)
            if store is not None:
                try:
                    log_ts = int(time.time())
                    store.add_reclaim_log({
                        "id": item["id"],
                        "title": item.get("name") or item["id"],
                        "kind": "incomplete",
                        "bytes": int(item.get("bytes") or 0),
                        "action": "delete_partial",
                        "seasons": 0,
                        "path": str(raw_path or ""),
                        "services": {
                            "filesystem": {"status": "updated", "detail": "Deleted incomplete file from disk", "ts": log_ts},
                            "headroom": {"status": "updated", "detail": "Removed from Incomplete list", "ts": log_ts},
                        },
                        "ts": log_ts,
                    })
                except Exception:
                    log.warning("Could not record reclaim log for %s", item.get("id"))
    if deleted:
        library.prune_deleted(store, deleted)
    library.invalidate()
    if store is not None:
        threading.Thread(target=_sync_after_delete, args=(cfg, store),
                         name="library-after-delete", daemon=True).start()
    return {"ok": True, "bytes": freed, "count": len(deleted), "fixture": False}


def _partial_roots(cfg: Config, store=None) -> List[str]:
    scan = os.path.expanduser(cfg.scan_path or "")
    roots = list(space.download_roots(scan))
    for extra in (cfg.tr_download_dirs or ()):
        if extra:
            expanded = os.path.expanduser(str(extra))
            if os.path.isdir(expanded) and expanded not in roots:
                roots.append(expanded)
    if store is not None:
        space_roots = _space_roots(store)
        for kind in ("movies", "tv"):
            for extra in space_roots.get(kind) or ():
                if extra:
                    expanded = os.path.expanduser(str(extra))
                    if os.path.isdir(expanded) and expanded not in roots:
                        roots.append(expanded)
    return roots


def fixture_removed() -> set:
    with _FIXTURE_LOCK:
        return set(_FIXTURE_REMOVED)


def fixture_reclaim_log() -> List[Dict]:
    with _FIXTURE_LOCK:
        return list(reversed(_FIXTURE_RECLAIM_LOG))


def reset_fixture_removed() -> None:
    with _FIXTURE_LOCK:
        _FIXTURE_REMOVED.clear()
        _FIXTURE_RECLAIM_LOG.clear()
