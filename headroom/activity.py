"""Aggregate active tasks and completed fix/reclaim/savings summaries."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from . import fixes, library, removal, replace

ACTIVE_SWAP_STATES = frozenset({
    "queued", "searching", "swapping", "grabbing", "downloading",
    "pending", "waiting", "importing",
})

SWAP_STATE_LABEL = {
    "queued": "Queued",
    "searching": "Searching",
    "swapping": "Swapping",
    "grabbing": "Grabbing",
    "downloading": "Downloading",
    "pending": "Pending",
    "waiting": "Waiting",
    "importing": "Importing",
}

_SWAP_SORT_RANK = {
    "importing": 0,
    "downloading": 1,
    "grabbing": 2,
    "swapping": 3,
    "searching": 4,
    "pending": 5,
    "waiting": 6,
    "queued": 7,
}

_GROUP_SHORT = {
    "missing_plex": "Missing in Plex",
    "missing_radarr": "Not imported",
    "not_in_radarr": "Not in Radarr/Sonarr",
}

_RECLAIM_ACTION_LABEL = {
    "radarr": "Removed from Radarr",
    "plex": "Removed from disk",
    "sonarr_series": "Series removed from Sonarr",
    "sonarr_seasons": "Seasons removed from Sonarr",
    "delete_partial": "Incomplete download removed",
    "movie": "Movie removed",
    "show": "Show removed",
}


def _swap_progress(job: Dict[str, Any]) -> Optional[int]:
    dl = job.get("download_status")
    if not isinstance(dl, dict):
        return None
    raw = dl.get("first_progress") if (dl.get("episodes") and dl.get("first_progress") is not None) else dl.get("progress")
    if raw is None:
        return None
    try:
        pct = int(round(float(raw)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, pct))


def _swap_detail(job: Dict[str, Any], state: str, progress_pct: Optional[int]) -> str:
    dl = job.get("download_status")
    if isinstance(dl, dict) and progress_pct is not None:
        attempt = int(dl.get("attempt") or job.get("attempt") or 1)
        prefix = ("Trying release %d of %d · " % (attempt, int(dl.get("max_attempts") or 3))) if attempt > 1 else ""
        return "%sDownloading · %d%%" % (prefix, progress_pct)
    msg = str(job.get("message") or "").strip()
    if msg:
        return msg
    return SWAP_STATE_LABEL.get(state, state.replace("_", " ").title())


def _fix_key(row: Dict[str, Any], fallback_idx: int) -> str:
    return str(row.get("id") or row.get("path") or row.get("title") or fallback_idx)


def _format_reclaim_detail(row: Dict[str, Any]) -> str:
    action = str(row.get("action") or "").strip()
    label = _RECLAIM_ACTION_LABEL.get(action, action.replace("_", " ").capitalize() if action else "Removed")
    seasons = int(row.get("seasons") or 0)
    if action == "sonarr_seasons" and seasons > 0:
        return "%s (%d season%s)" % (label, seasons, "" if seasons == 1 else "s")
    return label


def _empty_snapshot() -> Dict[str, Any]:
    return {
        "in_progress": [],
        "in_progress_count": 0,
        "overview_headline": "",
        "overview_sub": "",
        "summary": {
            "space_saved_bytes": 0,
            "swap_saved_bytes": 0,
            "deleted_bytes": 0,
            "reclaimed_count": 0,
            "swapped_count": 0,
            "deleted_count": 0,
            "fixed_count": 0,
            "fixed_runs_count": 0,
            "fixed_by_group": {},
            "in_progress_count": 0,
            "in_progress_saving_bytes": 0,
        },
        "reclaimed_recent": [],
        "fixed_recent": [],
        "fix_attention": [],
        "swap_attention": [],
        "attention_count": 0,
    }


def overview_banner(snap: Dict[str, Any]) -> Dict[str, Any]:
    items = list(snap.get("in_progress") or [])
    count = len(items)
    if count == 0:
        return {"headline": "", "sub": ""}
    if count == 1:
        one = items[0]
        headline = "%s · %s" % (one.get("title") or "Task", one.get("state") or "Running")
        sub = str(one.get("detail") or "")
        return {"headline": headline, "sub": sub}
    headline = "%d tasks in progress" % count
    swaps = sum(1 for item in items if item.get("kind") == "swap")
    parts: List[str] = []
    if swaps:
        parts.append("%d swap%s" % (swaps, "" if swaps == 1 else "s"))
    for item in items:
        if item.get("kind") != "swap":
            detail = str(item.get("title") or item.get("state") or "")
            if item.get("kind") == "fix" and item.get("detail"):
                detail = str(item["detail"])
            if detail:
                parts.append(detail)
    return {"headline": headline, "sub": " · ".join(parts[:3])}


def snapshot(cfg, store, monitor=None, mode: str = "live", state: str = "ready") -> Dict[str, Any]:
    """Return current in-progress tasks and historical fix/reclaim/savings summary."""
    if state == "empty" and mode != "live":
        return _empty_snapshot()

    now = int(time.time())
    in_progress: List[Dict[str, Any]] = []

    # 1. Running Library Fixes job
    fix_job = fixes.job_status() or {}
    if fix_job.get("running"):
        done = int(fix_job.get("done") or 0)
        total = int(fix_job.get("total") or 0)
        current = str(fix_job.get("current") or "").strip()
        if current and total:
            detail = "Fixing %s (%d of %d)" % (current, min(done + 1, total), total)
        elif total:
            detail = "%d of %d done" % (done, total)
        else:
            detail = "Running library fixes…"
        pct = int(round(done * 100.0 / total)) if total > 0 else None
        in_progress.append({
            "kind": "fix",
            "id": "fixes-job",
            "title": "Library fixes",
            "state": "Running",
            "detail": detail,
            "progress_pct": pct,
            "saving_bytes": 0,
            "current_bytes": 0,
            "href_kind": "fixes",
            "ts": now,
        })

    # 2. Replace / swap jobs (active, completed, and attention)
    raw_jobs = {}
    if store is not None:
        try:
            raw_jobs = store.replace_jobs() or {}
        except Exception:
            raw_jobs = {}

    active_swaps: List[tuple] = []
    completed_swaps: List[Dict[str, Any]] = []
    swap_attention: List[Dict[str, Any]] = []
    swap_saved_bytes = 0
    swapped_count = 0

    for item_id, raw_job in raw_jobs.items():
        if not isinstance(raw_job, dict):
            continue
        is_done = replace.swap_done(raw_job)
        st = str(raw_job.get("state") or "")
        if is_done:
            comp = replace.completed_job(raw_job)
            saved = max(0, int(comp.get("saved_bytes") or 0))
            cur = max(0, int(comp.get("current_bytes") or 0))
            new_b = max(0, int(comp.get("new_bytes") or 0))
            ts = int(comp.get("finished_at") or comp.get("updated_at") or comp.get("at") or 0)
            swap_saved_bytes += saved
            swapped_count += 1
            completed_swaps.append({
                "kind": "swap",
                "id": str(item_id),
                "title": str(comp.get("title") or item_id),
                "saved_bytes": saved,
                "current_bytes": cur,
                "new_bytes": new_b,
                "detail": str(comp.get("message") or "Swapped"),
                "ts": ts,
            })
            continue
        if st in ACTIVE_SWAP_STATES and (raw_job.get("background") or st in ("downloading", "grabbing", "importing")):
            pct = _swap_progress(raw_job)
            detail = _swap_detail(raw_job, st, pct)
            saving = max(0, int(raw_job.get("saved_bytes") or 0))
            active_swaps.append((
                _SWAP_SORT_RANK.get(st, 99),
                str(raw_job.get("title") or item_id).lower(),
                {
                    "kind": "swap",
                    "id": str(item_id),
                    "title": str(raw_job.get("title") or item_id),
                    "state": SWAP_STATE_LABEL.get(st, st.replace("_", " ").title()),
                    "detail": detail,
                    "progress_pct": pct,
                    "saving_bytes": saving,
                    "current_bytes": max(0, int(raw_job.get("current_bytes") or 0)),
                    "href_kind": "older" if raw_job.get("efficient") else "oversized",
                    "ts": int(raw_job.get("updated_at") or raw_job.get("at") or raw_job.get("started_at") or 0),
                },
            ))
            continue
        if st in ("failed", "no_release") and not raw_job.get("dismissed"):
            swap_attention.append({
                "kind": "swap",
                "id": str(item_id),
                "title": str(raw_job.get("title") or item_id),
                "state": "No release" if st == "no_release" else "Failed",
                "detail": str(raw_job.get("message") or ("No smaller release found" if st == "no_release" else "Swap failed")),
                "ts": int(raw_job.get("updated_at") or raw_job.get("at") or 0),
            })

    active_swaps.sort(key=lambda entry: (entry[0], entry[1]))
    in_progress.extend(entry[2] for entry in active_swaps)
    swap_attention.sort(key=lambda row: (-int(row.get("ts") or 0), str(row.get("title") or "")))
    swap_attention = swap_attention[:20]

    # 3. Running library sync
    sync = library.sync_status(cfg, store) if cfg is not None else {"running": False}
    if sync.get("running"):
        in_progress.append({
            "kind": "sync",
            "id": "library-sync",
            "title": "Library sync",
            "state": "Syncing",
            "detail": "Refreshing Plex, Radarr, Sonarr, and Tautulli data.",
            "progress_pct": None,
            "saving_bytes": 0,
            "current_bytes": 0,
            "href_kind": "overview",
            "ts": now,
        })

    # 4. Running directory scan
    if monitor is not None and getattr(monitor, "scanning", False):
        in_progress.append({
            "kind": "scan",
            "id": "dir-scan",
            "title": "Directory scan",
            "state": "Scanning",
            "detail": "Measuring folder sizes and scanning for leftover files.",
            "progress_pct": None,
            "saving_bytes": 0,
            "current_bytes": 0,
            "href_kind": "storage",
            "ts": now,
        })

    # 5. Reclaimed / deleted log
    reclaim_rows: List[Dict[str, Any]] = []
    if mode == "live" and store is not None:
        try:
            reclaim_rows = store.reclaim_log(limit=None) or []
        except Exception:
            reclaim_rows = []
    elif mode != "live":
        reclaim_rows = list(removal.fixture_reclaim_log())
        if store is not None:
            try:
                reclaim_rows.extend(store.reclaim_log(limit=None) or [])
            except Exception:
                pass

    deleted_bytes = 0
    deleted_count = 0
    deleted_items: List[Dict[str, Any]] = []
    for row in reclaim_rows:
        if not isinstance(row, dict):
            continue
        size = max(0, int(row.get("bytes") or 0))
        deleted_bytes += size
        deleted_count += 1
        deleted_items.append({
            "kind": "delete",
            "id": str(row.get("id") or ""),
            "title": str(row.get("title") or row.get("id") or "Removed item"),
            "saved_bytes": size,
            "current_bytes": size,
            "new_bytes": 0,
            "detail": _format_reclaim_detail(row),
            "ts": int(row.get("ts") or 0),
        })

    reclaimed_recent = list(completed_swaps) + deleted_items
    reclaimed_recent.sort(key=lambda r: (-int(r.get("ts") or 0), -int(r.get("saved_bytes") or 0), str(r.get("title") or "")))
    reclaimed_recent = reclaimed_recent[:40]

    # 6. Library fixes log summary (newest first from store.fix_log)
    fix_rows: List[Dict[str, Any]] = []
    if store is not None:
        try:
            fix_rows = store.fix_log(limit=None) or []
        except Exception:
            fix_rows = []

    fixed_seen: set = set()
    fixed_by_group: Dict[str, int] = {}
    fixed_runs_count = 0
    fixed_recent: List[Dict[str, Any]] = []
    attention_seen: set = set()
    fix_attention: List[Dict[str, Any]] = []

    # Rows are returned newest-first from storage.fix_log(), so the first time
    # we see an item key represents its latest recorded outcome.
    latest_status_by_key: Dict[str, str] = {}
    for idx, row in enumerate(fix_rows):
        if not isinstance(row, dict):
            continue
        key = _fix_key(row, idx)
        status = str(row.get("status") or "")
        if key not in latest_status_by_key:
            latest_status_by_key[key] = status
        if status == "Fixed":
            fixed_runs_count += 1
            if key not in fixed_seen:
                fixed_seen.add(key)
                grp = str(row.get("group") or "")
                if grp:
                    fixed_by_group[grp] = fixed_by_group.get(grp, 0) + 1
                if len(fixed_recent) < 30:
                    fixed_recent.append({
                        "id": str(row.get("id") or ""),
                        "title": str(row.get("title") or row.get("id") or "Fix item"),
                        "group": grp,
                        "group_label": _GROUP_SHORT.get(grp, grp.replace("_", " ").capitalize() if grp else "Fix"),
                        "status": "Fixed",
                        "detail": str(row.get("detail") or ""),
                        "ts": int(row.get("ts") or 0),
                    })
        else:
            if key not in attention_seen and latest_status_by_key.get(key) != "Fixed":
                attention_seen.add(key)
                if len(fix_attention) < 20:
                    grp = str(row.get("group") or "")
                    fix_attention.append({
                        "id": str(row.get("id") or ""),
                        "title": str(row.get("title") or row.get("id") or "Fix item"),
                        "group": grp,
                        "group_label": _GROUP_SHORT.get(grp, grp.replace("_", " ").capitalize() if grp else "Fix"),
                        "status": status or "Needs attention",
                        "detail": str(row.get("detail") or ""),
                        "ts": int(row.get("ts") or 0),
                    })

    snap = {
        "in_progress": in_progress,
        "in_progress_count": len(in_progress),
        "summary": {
            "space_saved_bytes": swap_saved_bytes + deleted_bytes,
            "swap_saved_bytes": swap_saved_bytes,
            "deleted_bytes": deleted_bytes,
            "reclaimed_count": swapped_count + deleted_count,
            "swapped_count": swapped_count,
            "deleted_count": deleted_count,
            "fixed_count": len(fixed_seen),
            "fixed_runs_count": fixed_runs_count,
            "fixed_by_group": fixed_by_group,
            "in_progress_count": len(in_progress),
            "in_progress_saving_bytes": sum(int(x.get("saving_bytes") or 0) for x in in_progress),
        },
        "reclaimed_recent": reclaimed_recent,
        "fixed_recent": fixed_recent,
        "fix_attention": fix_attention,
        "swap_attention": swap_attention,
        "attention_count": len(fix_attention) + len(swap_attention),
    }
    banner = overview_banner(snap)
    snap["overview_headline"] = banner["headline"]
    snap["overview_sub"] = banner["sub"]
    return snap
