"""Replace stalled background downloads without changing library files."""

import copy
import logging
import math
import os
import re
import threading
import time
from datetime import datetime

from . import library
from .servarr import ServiceError

log = logging.getLogger("headroom.stalls")
MAX_ATTEMPTS = 3
GAVE_UP = "Gave up: no release finished downloading. Your current file was kept"
_ACTIVE = set()
_LOCK = threading.Lock()


def _r():
    from . import replace
    return replace


def norm(value):
    text = str(value or "").strip().lower()
    text = re.sub(r"^(?:www\.)?[a-z0-9-]+\.(?:com|org|net|to|tv|me|mx|cc)\s*[- ]\s*", "", text)
    text = re.sub(r"\.(mkv|mp4|avi|m4v)$", "", text)
    return re.sub(r"[^a-z0-9]", "", text)


def same_title(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    if a == b:
        return True
    # Some indexers truncate release names.
    short, long = sorted((a, b), key=len)
    return len(short) >= 40 and long.startswith(short)


def _timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return float(value)
        if value:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        pass
    return 0.0


def progress(row):
    try:
        size = float(row.get("size") or 0)
        left = row.get("sizeleft")
        if size <= 0:
            # A magnet may still be waiting for metadata.
            return 0.0 if "size" in row and row.get("size") is not None else None
        if left is None:
            return None
        return round(max(0.0, min(100.0, (size - float(left)) * 100.0 / size)), 4)
    except (TypeError, ValueError):
        return None


def completed(row):
    p = progress(row)
    status = str(row.get("status") or "").lower()
    state = str(row.get("trackedDownloadState") or "").lower()
    return (status == "completed" or state in (
        "importpending", "importing", "imported", "importblocked", "failedpending", "downloadfailedpending"
    ) or (p is not None and p >= 100.0))


def client_for(cfg, item_id):
    r = _r()
    if item_id.startswith("movie-"):
        return r.Radarr(cfg.radarr_url, cfg.radarr_api_key)
    return r.Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)


def _key(item_id, row):
    if item_id.startswith("movie-"):
        return "movie"
    if row.get("episodeId") is not None:
        return "episode-%s" % row["episodeId"]
    return "season"


def _guid_list(job):
    guid = str(job.get("guid") or "")
    if guid.startswith("episodes:"):
        return [g for g in guid[len("episodes:"):].split(",") if g]
    return [guid] if guid else []


def _initial(cfg, item_id, job, row, now):
    grabbed = float(job.get("grabbed_at") or job.get("at") or 0) or _timestamp(row.get("added")) or now
    key = _key(item_id, row)
    guid = str(job.get("guid") or "")
    title = str(job.get("release_title") or "")
    matched = None
    for ep in job.get("episode_releases") or []:
        if key == "episode-%s" % ep.get("episode_id"):
            matched = ep
        elif not matched and same_title(ep.get("title"), row.get("title")):
            matched = ep
    if matched:
        guids = [str(matched.get("guid") or "")]
        titles = [str(matched.get("title") or "")]
    else:
        guids = _guid_list(job)
        titles = [title] if title and title != "Smaller episode releases" else []
    if row.get("title"):
        titles.append(str(row["title"]))
    return {
        "grabbed_at": grabbed,
        "progress_at": grabbed,
        "checked_at": now,
        "progress": 0.0,
        "attempt": int(job.get("attempt") or 1),
        "download_id": str(row.get("downloadId") or ""),
        "queue_id": row.get("id"),
        "title": str(row.get("title") or title),
        "tried_guids": [g for g in dict.fromkeys(guids) if g],
        "tried_titles": [t for t in dict.fromkeys(titles) if t],
    }


def _movie_rows(job, rows):
    if not rows:
        return []
    track = (job.get("downloads") or {}).get("movie") or {}
    did = str(track.get("download_id") or "")
    if did:
        same = [q for q in rows if str(q.get("downloadId") or "") == did]
        if same:
            return same
        # Don't attach a different download to an already identified attempt.
        expected = str(job.get("release_title") or "")
        return [q for q in rows if not track.get("replaced") and same_title(q.get("title"), expected)][:1]
    titles = [job.get("release_title")] + list(track.get("tried_titles") or [])[-1:]
    matches = [q for q in rows if any(same_title(q.get("title"), t) for t in titles)]
    if matches:
        return matches[:1]
    if len(rows) == 1:
        row = rows[0]
        started = float(job.get("grabbed_at") or job.get("at") or 0)
        added = _timestamp(row.get("added"))
        if started and added and added < started - 600:
            return []
        return rows
    size = float(job.get("release_bytes") or 0)
    return [q for q in rows if size and abs(float(q.get("size") or 0) - size) <= max(1024 ** 2, size * .02)][:1]


def _inside(path, folder):
    if not path or not folder:
        return False
    path, folder = os.path.normpath(str(path)), os.path.normpath(str(folder))
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def _library_unchanged_or_check(cfg, item_id, job, pending):
    """Return whether it is safe to remove/replace this download."""
    r = _r()
    if item_id.startswith("movie-"):
        movie = r.Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(item_id.split("-")[1]))
        f = movie.get("movieFile") or {}
        size = int(f.get("size") or movie.get("sizeOnDisk") or 0)
        current = int(job.get("current_bytes") or 0)
        folder = str(movie.get("path") or "")
        if _inside(pending.get("output_path"), folder) or (
                f.get("path") and os.path.normpath(str(pending.get("output_path") or "")) == os.path.normpath(str(f["path"]))):
            raise r.ReplaceError("The queued download points to the library. It was left in place.")
        if size and current and size != current:
            return False
        return True
    _, sid, season = item_id.split("-")
    sonarr = r.Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    series = sonarr.series_one(int(sid))
    if _inside(pending.get("output_path"), series.get("path")):
        raise r.ReplaceError("The queued download points to the library. It was left in place.")
    episodes = {str(e.get("id")): e for e in sonarr.episodes(int(sid))}
    for eid, original in (pending.get("episode_files") or {}).items():
        ep = episodes.get(str(eid))
        if ep is not None and original is not None and ep.get("episodeFileId") != original:
            return False
    return True


def _remove(cfg, item_id, pending):
    r = _r()
    rows = r._queue_rows(cfg, item_id)
    ids = {str(i) for i in pending.get("queue_ids") or []}
    did = str(pending.get("download_id") or "")
    if did:
        current = [q for q in rows if str(q.get("downloadId") or "") == did]
    else:
        current = [q for q in rows if str(q.get("id")) in ids]
    if not current:
        return False
    # Recheck immediately before removal in case the download finished meanwhile.
    if pending.get("stage", "remove") == "remove":
        for q in current:
            if completed(q):
                pending["cancelled"] = True
                return False
    # If any member made further progress, keep the download.
    if not _library_unchanged_or_check(cfg, item_id, pending["_job"], pending):
        pending["cancelled"] = True
        return False
    for q in current:
        p = progress(q)
        old = (pending.get("progress") or {}).get(_key(item_id, q))
        if p is not None and old is not None and p > float(old):
            pending["cancelled"] = True
            return False
    target = current[0]
    if target.get("id") is None:
        raise r.ReplaceError("The stalled download has no queue ID. It was left in place.")
    client_for(cfg, item_id).delete("/api/v3/queue/%d" % int(target["id"]), {
        "removeFromClient": "true",
        "blocklist": "true",
        # Headroom chooses the next release using its own filters and attempt limit.
        "skipRedownload": "true",
    })
    return True


def _deadline(cfg, track):
    start_hours = float(getattr(cfg, "stall_start_hours", 24))
    progress_hours = float(getattr(cfg, "stall_progress_hours", 48))
    if float(track.get("progress") or 0) <= 0:
        return float(track["grabbed_at"]) + start_hours * 3600
    return float(track["progress_at"]) + progress_hours * 3600


def _stalled(cfg, track, now):
    deadline = _deadline(cfg, track)
    if float(track.get("progress") or 0) <= 0:
        return now > deadline
    return now >= deadline


def check(cfg, store, item_id, job, current, now_bytes):
    """Update progress and start replacing stalled downloads. True means this poll is done."""
    r = _r()
    if not job.get("background") or not (item_id.startswith("movie-") or item_id.startswith("season-")):
        return False
    if job.get("stall_pending"):
        dispatch(cfg, store, item_id)
        return True
    if item_id.startswith("movie-") and current and now_bytes and now_bytes < current:
        return False
    if item_id.startswith("season-") and not job.get("individual_episodes") and not job.get("season_imports") \
            and job.get("release_title") != "Smaller episode releases" and current and now_bytes and now_bytes < current:
        return False

    if job.get("state") == "downloading":
        from . import vanished
        if vanished.check(cfg, store, item_id, job):
            return True

    rows = r._queue_rows(cfg, item_id)
    removed_ids = set(job.get("removed_downloads") or [])
    if removed_ids:
        rows = [q for q in rows if str(q.get("downloadId") or "") not in removed_ids]
    if item_id.startswith("movie-"):
        rows = _movie_rows(job, rows)
    before = copy.deepcopy({k: job.get(k) for k in ("downloads", "download_status")})
    now = time.time()
    downloads = copy.deepcopy(job.get("downloads") or {})
    stalled = []
    statuses = []

    for row in rows:
        key = _key(item_id, row)
        track = downloads.get(key)
        if track is None:
            track = _initial(cfg, item_id, job, row, now)
            downloads[key] = track
        did = str(row.get("downloadId") or "")
        new_download = (track.get("awaiting_download") and (
            not did or did not in (job.get("removed_downloads") or [])))
        if new_download:
            track["download_id"] = did
            track["queue_id"] = row.get("id")
            track["title"] = str(row.get("title") or track.get("title") or "")
            track.pop("awaiting_download", None)
        elif track.get("download_id") and did and track["download_id"] != did:
            continue

        if completed(row):
            track["progress"] = 100.0
            track["completed"] = True
            continue
        p = progress(row)
        if p is None:
            continue
        track["completed"] = False
        if p > float(track.get("progress") or 0):
            track["progress"] = p
            track["progress_at"] = now
        track["deadline"] = _deadline(cfg, track)
        statuses.append((key, row, track))
        if _stalled(cfg, track, now):
            stalled.append((key, row))

    if downloads:
        job["downloads"] = downloads
    if statuses:
        key, row, track = min(statuses, key=lambda x: float(x[2].get("deadline") or now))
        attempt = max(int(t.get("attempt") or 1) for _, _, t in statuses)
        job["download_status"] = {
            "progress": round(float(track.get("progress") or 0), 1),
            "deadline": track.get("deadline"),
            "attempt": attempt,
            "max_attempts": MAX_ATTEMPTS,
            "episode_id": row.get("episodeId"),
            "episodes": len(statuses) if item_id.startswith("season-") else 0,
        }
        if item_id.startswith("season-"):
            job["download_status"]["progress"] = round(
                sum(float(t.get("progress") or 0) for _, _, t in statuses) / len(statuses), 1)
            job["download_status"]["first_progress"] = round(float(track.get("progress") or 0), 1)
    else:
        job.pop("download_status", None)

    if stalled:
        groups = []
        seen = set()
        stalled_keys = {k for k, _ in stalled}
        for key, row in stalled:
            did = str(row.get("downloadId") or "")
            group_id = did or ("queue-%s" % row.get("id"))
            if group_id in seen:
                continue
            seen.add(group_id)
            members = [q for q in rows if (str(q.get("downloadId") or "") == did if did else q is row)]
            member_keys = [_key(item_id, q) for q in members]
            # Removing a shared torrent removes every episode in it. Only do so
            # when all of its episodes are themselves stalled.
            if any(k not in stalled_keys for k in member_keys):
                continue
            if row.get("id") is None:
                log.warning("Cannot remove stalled download for %s: queue item has no ID", item_id)
                continue
            full_season = item_id.startswith("season-") and (
                row.get("episodeId") is None or
                (len(members) > 1) or
                (job.get("release_title") != "Smaller episode releases" and
                 not job.get("individual_episodes") and len(rows) == len(members) and
                 did and sum(1 for q in r.Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).queue()
                             if str(q.get("downloadId") or "") == did) > 1))
            tried_guids, tried_titles = [], []
            for k in member_keys:
                tried_guids.extend(downloads[k].get("tried_guids") or [])
                tried_titles.extend(downloads[k].get("tried_titles") or [])
            pending = {
                "keys": member_keys,
                "queue_ids": [q.get("id") for q in members],
                "download_id": did,
                "output_path": r._output_folder(row),
                "stage": "remove",
                "episode_id": None if item_id.startswith("movie-") or full_season else row.get("episodeId"),
                "attempt": max(int(downloads[k].get("attempt") or 1) for k in member_keys),
                "tried_guids": list(dict.fromkeys(tried_guids)),
                "tried_titles": list(dict.fromkeys(tried_titles)),
                "progress": { _key(item_id, q): float(downloads[_key(item_id, q)].get("progress") or 0)
                              for q in members},
            }
            if item_id.startswith("season-"):
                sid = int(item_id.split("-")[1])
                eps = {str(e.get("id")): e for e in
                       r.Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).episodes(sid)}
                pending["episode_files"] = {
                    str(q["episodeId"]): eps[str(q["episodeId"])].get("episodeFileId")
                    for q in members if q.get("episodeId") is not None and str(q["episodeId"]) in eps
                }
            groups.append(pending)
        if groups:
            for group in groups:
                job.setdefault("stall_pending", []).append(group)
            job["state"] = "downloading"
            store.save_replace_job(item_id, job)
            dispatch(cfg, store, item_id)
            return True

    after = {k: job.get(k) for k in ("downloads", "download_status")}
    if before != after or (downloads and not (store.replace_jobs().get(item_id) or {}).get("downloads")):
        store.save_replace_job(item_id, job)
    return False


def _work_key(store, item_id):
    return (str(getattr(store, "path", id(store))), str(item_id))


def dispatch(cfg, store, item_id):
    saved = store.replace_jobs().get(item_id) or {}
    pending = saved.get("stall_pending") or []
    if pending and float(pending[0].get("retry_at") or 0) > time.time():
        return
    key = _work_key(store, item_id)
    with _LOCK:
        if key in _ACTIVE:
            return
        _ACTIVE.add(key)

    def run():
        try:
            library.activate(cfg, store)
            process(cfg, store, item_id)
        except Exception:
            log.exception("Could not replace stalled download for %s", item_id)
        finally:
            with _LOCK:
                _ACTIVE.discard(key)
            try:
                _r().model.clear_runtime()
            except Exception:
                pass

    threading.Thread(target=run, daemon=True, name="headroom-stalled-download").start()


def _blocklist(client, item_id):
    records = []
    if item_id.startswith("movie-"):
        mid = int(item_id.split("-")[1])
        data = client.get("/api/v3/blocklist/movie", {"movieId": mid})
        records = data if isinstance(data, list) else list((data or {}).get("records") or [])
    else:
        sid = int(item_id.split("-")[1])
        page = 1
        while True:
            data = client.get("/api/v3/blocklist", {"page": page, "pageSize": 200}) or {}
            batch = list(data.get("records") or []) if isinstance(data, dict) else list(data)
            records.extend(b for b in batch if int(b.get("seriesId") or 0) == sid)
            total = int(data.get("totalRecords") or 0) if isinstance(data, dict) else len(batch)
            if not batch or page * 200 >= total:
                break
            page += 1
    return records


def excluded(release, context):
    if not context:
        return False
    guid = str(release.get("guid") or "")
    if guid and guid in context["guids"]:
        return True
    title = str(release.get("title") or "")
    if any(same_title(title, t) for t in context["titles"]):
        return True
    info = str(release.get("infoHash") or release.get("torrentInfoHash") or "").lower()
    if info and info in context.get("hashes", set()):
        return True
    reasons = release.get("rejections") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    text = " ".join(str(x.get("reason") or x) if isinstance(x, dict) else str(x) for x in reasons).lower()
    return "blocklist" in text or "blacklist" in text


def _finish_give_up(cfg, store, item_id, job, pending):
    downloads = job.setdefault("downloads", {})
    for key in pending["keys"]:
        if key in downloads:
            downloads[key]["gave_up"] = True
    job["stall_pending"] = [p for p in job.get("stall_pending") or [] if p is not pending and p.get("keys") != pending.get("keys")]
    store.save_replace_job(item_id, job)


def give_up(cfg, store, item_id, job):
    job.update(state="failed", message=GAVE_UP, gave_up=True, notified=False, dismissed=False)
    job.pop("stall_pending", None)
    job.pop("download_status", None)
    store.save_replace_job(item_id, job)
    _r()._correct_missing_movie_message(cfg, store, item_id)
    if item_id.startswith("movie-"):
        saved = (store.replace_jobs() or {}).get(item_id) or {}
        if saved.get("message"):
            job["message"] = saved["message"]
    _r()._finish_notice(cfg, store, item_id)


def _fallback_entry(cfg, item_id, job):
    r = _r()
    entry = {"id": item_id, "title": job.get("title") or item_id,
             "bytes": int(job.get("current_bytes") or 0),
             "kind": "season" if item_id.startswith("season-") else "movie", "seasons": []}
    if item_id.startswith("movie-"):
        movie = r.Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(item_id.split("-")[1]))
        quality = ((movie.get("movieFile") or {}).get("quality") or {}).get("quality") or {}
        entry["quality"] = quality.get("name") or ""
        entry["original_language"] = (movie.get("originalLanguage") or {}).get("name") or ""
    return entry


def _search_one(cfg, item_id, job, pending, context):
    r = _r()
    token = r._STALL_SEARCH.set(context)
    deadline = r._SEARCH_DEADLINE.set(time.monotonic() + r.BACKGROUND_SEARCH_SECONDS)
    try:
        found = r.search(cfg, item_id, efficient=bool(job.get("efficient")), swap=bool(job.get("swap")))
    finally:
        r._SEARCH_DEADLINE.reset(deadline)
        r._STALL_SEARCH.reset(token)
    current = int(found.get("current_bytes") or job.get("current_bytes") or 0)
    result = []
    for row in found.get("releases") or []:
        size = int(row.get("bytes") or 0)
        if size <= 0 or int(row.get("saved_bytes") or 0) <= 0 or (current and size >= current):
            continue
        if excluded({"guid": row.get("guid"), "title": row.get("title")}, context):
            continue
        if any(excluded({"guid": e.get("guid"), "title": e.get("title")}, context)
               for e in row.get("episodes") or []):
            continue
        result.append(row)
    return result


def _pending_present(item_id, pending, row):
    did = str(pending.get("download_id") or "").lower()
    if did and str(row.get("downloadId") or "").lower() == did:
        return True
    key = _key(item_id, row)
    if key not in pending.get("keys", []):
        return False
    return any(same_title(row.get("title"), t) for t in pending.get("tried_titles") or []) or not did


def process(cfg, store, item_id):
    return _r()._serialized_swap(_process)(cfg, store, item_id)


def _process(cfg, store, item_id):
    r = _r()
    job = copy.deepcopy(store.replace_jobs().get(item_id) or {})
    while job.get("stall_pending"):
        pending = job["stall_pending"][0]
        if float(pending.get("retry_at") or 0) > time.time():
            return
        try:
            if pending.get("stage") == "search" and pending.get("vanished") and not pending.get("rechecked"):
                pending["rechecked"] = True
                rows = r._queue_rows(cfg, item_id)
                if any(_pending_present(item_id, pending, q) for q in rows):
                    # The download reappeared; keep following it instead of grabbing a duplicate.
                    for key in pending["keys"]:
                        tr = (job.get("downloads") or {}).get(key)
                        if tr is not None:
                            tr.pop("vanished", None)
                    did = pending.get("download_id")
                    if did in (job.get("removed_downloads") or []):
                        job["removed_downloads"].remove(did)
                    job["stall_pending"].pop(0)
                    store.save_replace_job(item_id, job)
                    continue

            if pending.get("stage") == "remove":
                check_pending = dict(pending)
                check_pending["_job"] = job
                removed = _remove(cfg, item_id, check_pending)
                if not removed:
                    # The download disappeared or progressed. Recheck the library
                    # and queue on the next monitor pass rather than grabbing a duplicate.
                    job["stall_pending"].pop(0)
                    store.save_replace_job(item_id, job)
                    continue
                if pending.get("download_id"):
                    job.setdefault("removed_downloads", [])
                    if pending["download_id"] not in job["removed_downloads"]:
                        job["removed_downloads"].append(pending["download_id"])
                pending["stage"] = "search"
                pending["next_attempt"] = int(pending.get("attempt") or 1) + 1
                store.save_replace_job(item_id, job)

            if pending.get("stage") == "grabbing":
                # A restart during grabbing may have left a successful download.
                rows = r._queue_rows(cfg, item_id)
                wanted = pending.get("candidate") or {}
                matches = [q for q in rows if same_title(q.get("title"), wanted.get("title")) or
                           any(same_title(q.get("title"), e.get("title")) for e in wanted.get("episodes") or [])]
                if matches:
                    _record_success(job, item_id, pending, wanted)
                    store.save_replace_job(item_id, job)
                    continue
                pending["stage"] = "search"
                pending["next_attempt"] = int(pending.get("next_attempt") or 2) + 1

            while int(pending.get("next_attempt") or 2) <= MAX_ATTEMPTS:
                client = client_for(cfg, item_id)
                blocked = _blocklist(client, item_id)
                context = {
                    "guids": set(pending.get("tried_guids") or []),
                    "titles": list(pending.get("tried_titles") or []),
                    "hashes": set(str(x).lower() for x in job.get("removed_downloads") or []),
                    "episode_id": pending.get("episode_id"),
                    "item_id": item_id,
                    "entry": None,
                }
                tried = job.get("tried") or {}
                context["guids"].update(str(g) for g in tried.get("guids") or [])
                context["titles"].extend(str(t) for t in tried.get("titles") or [])
                context["hashes"].update(str(d).lower() for d in tried.get("download_ids") or [])
                for b in blocked:
                    if b.get("sourceTitle"):
                        context["titles"].append(str(b["sourceTitle"]))
                    for field in ("guid",):
                        if b.get(field):
                            context["guids"].add(str(b[field]))
                    if b.get("torrentInfoHash"):
                        context["hashes"].add(str(b["torrentInfoHash"]).lower())
                context["entry"] = _fallback_entry(cfg, item_id, job)
                candidates = _search_one(cfg, item_id, job, pending, context)
                if not candidates:
                    break
                candidate = candidates[0]
                # The library may have changed while the indexer search was running.
                # For a season pack this also protects episodes imported meanwhile.
                if not _library_unchanged_or_check(cfg, item_id, job, dict(pending, output_path="")):
                    job["stall_pending"].pop(0)
                    store.save_replace_job(item_id, job)
                    break
                now = time.time()
                pending["stage"] = "grabbing"
                pending["candidate"] = candidate
                if candidate.get("guid"):
                    pending.setdefault("tried_guids", []).append(str(candidate["guid"]))
                for e in candidate.get("episodes") or []:
                    if e.get("guid"):
                        pending.setdefault("tried_guids", []).append(str(e["guid"]))
                if candidate.get("title") and not candidate.get("episodes"):
                    pending.setdefault("tried_titles", []).append(str(candidate["title"]))
                store.save_replace_job(item_id, job)
                try:
                    r._grab_release(cfg, item_id, str(candidate.get("guid") or ""),
                                    int(candidate.get("indexer_id") or 0),
                                    candidate.get("episodes") if isinstance(candidate.get("episodes"), list) else None)
                except ServiceError as exc:
                    log.warning("Could not grab another release for %s: %s", item_id, exc)
                    # It may have reached the manager despite the error.
                    try:
                        rows = r._queue_rows(cfg, item_id)
                    except ServiceError:
                        raise
                    matches = [q for q in rows if same_title(q.get("title"), candidate.get("title")) or
                               any(same_title(q.get("title"), e.get("title"))
                                   for e in candidate.get("episodes") or [])]
                    if matches:
                        _record_success(job, item_id, pending, candidate)
                        store.save_replace_job(item_id, job)
                        break
                    if candidate.get("episodes"):
                        # Avoid duplicating a partially submitted episode bundle.
                        raise r.ReplaceError("Sonarr could not grab all replacement episodes.")
                    pending["stage"] = "search"
                    pending["next_attempt"] = int(pending.get("next_attempt") or 2) + 1
                    store.save_replace_job(item_id, job)
                    continue
                pending["grabbed_at"] = now
                _record_success(job, item_id, pending, candidate)
                store.save_replace_job(item_id, job)
                break
            else:
                pass

            if job.get("stall_pending") and job["stall_pending"][0] is pending:
                _finish_give_up(cfg, store, item_id, job, pending)
                if item_id.startswith("movie-"):
                    give_up(cfg, store, item_id, job)
                    return
        except (ServiceError, r.ReplaceError) as exc:
            log.warning("Stalled download recovery for %s will retry: %s", item_id, exc)
            if pending.get("stage") == "grabbing":
                # Next run checks whether the manager received the grab.
                pass
            pending["errors"] = int(pending.get("errors") or 0) + 1
            if isinstance(exc, r.ReplaceError) and "points to the library" in str(exc):
                job["stall_pending"].pop(0)
                job.update(state="failed", message=str(exc), notified=False)
                store.save_replace_job(item_id, job)
                r._finish_notice(cfg, store, item_id)
                return
            if pending["errors"] >= 3:
                _finish_give_up(cfg, store, item_id, job, pending)
                if pending.get("stage") in ("remove", "grabbing"):
                    # Don't claim an uncertain download was removed.
                    job.update(state="failed", notified=False,
                               message="Could not replace the stalled download. Your current file was kept. %s" % exc)
                    job.pop("download_status", None)
                    store.save_replace_job(item_id, job)
                    r._finish_notice(cfg, store, item_id)
                    return
                if item_id.startswith("movie-"):
                    give_up(cfg, store, item_id, job)
                    return
            else:
                pending["retry_at"] = time.time() + 60
                store.save_replace_job(item_id, job)
                return

    job.pop("stall_pending", None)
    store.save_replace_job(item_id, job)


def _record_success(job, item_id, pending, candidate):
    now = float(pending.get("grabbed_at") or time.time())
    attempt = int(pending.get("next_attempt") or 2)
    downloads = job.setdefault("downloads", {})
    for key in pending["keys"]:
        old = downloads.get(key) or {}
        title = str(candidate.get("title") or "")
        tried_titles = list(pending.get("tried_titles") or [])
        tried_guids = list(pending.get("tried_guids") or [])
        if candidate.get("episodes"):
            eid = key.split("-", 1)[1] if key.startswith("episode-") else ""
            ep = next((e for e in candidate["episodes"] if str(e.get("episode_id")) == eid), None)
            if ep:
                title = str(ep.get("title") or "")
                # Keep other episodes' initial GUIDs out of this episode's own list
                # only where possible; excluding previous releases remains safe.
                tried_guids = list(dict.fromkeys(list(old.get("tried_guids") or []) + [str(ep.get("guid") or "")]))
                tried_titles = list(dict.fromkeys(list(old.get("tried_titles") or []) + [title]))
        downloads[key] = {
            "grabbed_at": now, "progress_at": now, "checked_at": now,
            "progress": 0.0, "attempt": attempt, "download_id": "",
            "queue_id": None, "awaiting_download": True, "title": title,
            "tried_guids": [g for g in tried_guids if g],
            "tried_titles": [t for t in tried_titles if t],
            "replaced": True,
        }
    if item_id.startswith("movie-"):
        job.update(guid=str(candidate.get("guid") or ""), indexer_id=int(candidate.get("indexer_id") or 0),
                   release_title=str(candidate.get("title") or ""),
                   release_bytes=int(candidate.get("bytes") or 0),
                   saved_bytes=int(candidate.get("saved_bytes") or 0),
                   grabbed_at=now, attempt=attempt, at=job.get("at") or int(now))
    else:
        if candidate.get("episodes"):
            job["individual_episodes"] = True
        if pending.get("episode_id") is None:
            job.update(guid=str(candidate.get("guid") or ""), indexer_id=int(candidate.get("indexer_id") or 0),
                       release_title=str(candidate.get("title") or ""),
                       release_bytes=int(candidate.get("bytes") or 0),
                       saved_bytes=int(candidate.get("saved_bytes") or 0))
        job["attempt"] = max(int(job.get("attempt") or 1), attempt)
    job.pop("import_retries", None)
    job["state"] = "downloading"
    job["notified"] = False
    job["message"] = "Trying release %d of %d" % (attempt, MAX_ATTEMPTS)
    job["download_status"] = {"progress": 0.0, "deadline": None, "attempt": attempt,
                              "max_attempts": MAX_ATTEMPTS}
    job["stall_pending"] = job.get("stall_pending", [])[1:]
