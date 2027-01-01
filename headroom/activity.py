"""Aggregate active tasks, full reclaim/swap history, and per-item audit details."""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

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

_SERVICE_META = {
    "radarr": {"name": "Radarr", "icon": "movie"},
    "sonarr": {"name": "Sonarr", "icon": "season"},
    "transmission": {"name": "Transmission", "icon": "other"},
    "plex": {"name": "Plex", "icon": "overview"},
    "filesystem": {"name": "Server disk", "icon": "storage"},
    "headroom": {"name": "Headroom", "icon": "activity"},
}

_SERVICE_ORDER = ("radarr", "sonarr", "filesystem", "transmission", "plex", "headroom")

_SERVICE_STATUS_META = {
    "updated": ("Updated", "ok"),
    "checked": ("Checked", "muted"),
    "pending": ("Pending", "live"),
    "unchanged": ("Unchanged", "muted"),
    "skipped": ("Skipped", "warn"),
    "failed": ("Failed", "error"),
    "not_recorded": ("Not recorded", "muted"),
}

_SAFE_TEXT_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_BTIH_RE = re.compile(r"urn:btih:([a-fA-F0-9]{12,40}|[a-zA-Z2-7]{16,32})", re.IGNORECASE)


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
        return _redact_urls(msg)
    return SWAP_STATE_LABEL.get(state, state.replace("_", " ").title())


def _short_reason(job: Dict[str, Any], outcome: str) -> str:
    raw = _redact_urls(str(job.get("message") or "").strip())
    if raw:
        return raw
    if outcome == "skipped":
        return "No smaller equivalent-quality release found"
    if outcome == "cancelled":
        return "Cancelled — original file kept"
    return "Swap failed — original file kept"


def _fix_key(row: Dict[str, Any], fallback_idx: int) -> str:
    return str(row.get("id") or row.get("path") or row.get("title") or fallback_idx)


def _format_reclaim_detail(row: Dict[str, Any]) -> str:
    action = str(row.get("action") or "").strip()
    label = _RECLAIM_ACTION_LABEL.get(action, action.replace("_", " ").capitalize() if action else "Removed")
    seasons = int(row.get("seasons") or 0)
    if action == "sonarr_seasons" and seasons > 0:
        return "%s (%d season%s)" % (label, seasons, "" if seasons == 1 else "s")
    return label


def _format_timestamp(ts: int) -> str:
    val = int(ts or 0)
    if val <= 0:
        return ""
    try:
        return time.strftime("%d %b %Y, %H:%M", time.localtime(val))
    except (OSError, OverflowError, ValueError):
        return ""


def _redact_urls(text: str) -> str:
    """Strip any URLs (which could carry tracker passkeys or API keys) from free text."""
    if not text:
        return ""
    if "magnet:?" in text.lower():
        info = _sanitize_guid(text)
        return info["name"] or "magnet link"
    return _SAFE_TEXT_URL_RE.sub("[link removed]", text).strip()


def _sanitize_guid(guid: Any) -> Dict[str, str]:
    """Never expose raw tracker URLs or passkeys from a release guid."""
    raw = str(guid or "").strip()
    if not raw:
        return {"name": "", "infohash": ""}
    if raw.lower().startswith("magnet:?"):
        query = raw.split("?", 1)[1]
        parsed = urllib.parse.parse_qs(query, keep_blank_values=False)
        dn = (parsed.get("dn") or [""])[0]
        dn = _SAFE_TEXT_URL_RE.sub("", str(dn or "")).strip()
        infohash = ""
        for xt in parsed.get("xt") or []:
            m = _BTIH_RE.search(str(xt))
            if m:
                infohash = m.group(1)[:12].lower()
                break
        return {"name": dn, "infohash": infohash}
    return {"name": "", "infohash": ""}


def _parse_release_meta(name: str) -> Dict[str, str]:
    """Extract clean human-readable release badges from a release or file title."""
    text = str(name or "").strip()
    if not text:
        return {}
    meta: Dict[str, str] = {}
    m_res = re.search(r"(?:^|[^a-z0-9])(2160p|4k|uhd|1080p|720p|576p|480p)(?:$|[^a-z0-9])", text, re.IGNORECASE)
    if m_res:
        tok = m_res.group(1).lower()
        meta["resolution"] = "2160p" if tok in ("2160p", "4k", "uhd") else tok

    if re.search(r"(?:^|[^a-z0-9])(av1)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["codec"] = "AV1"
    elif re.search(r"(?:x265|h[ ._-]?265|hevc)", text, re.IGNORECASE):
        meta["codec"] = "HEVC"
    elif re.search(r"(?:x264|h[ ._-]?264|avc)", text, re.IGNORECASE):
        meta["codec"] = "H.264"
    elif re.search(r"(?:^|[^a-z0-9])(xvid|divx)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["codec"] = "Xvid"

    if re.search(r"(?:^|[^a-z0-9])(remux)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["source"] = "Remux"
    elif re.search(r"(?:^|[^a-z0-9])(uhd[ ._-]?bluray|bluray|bdrip|brrip)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["source"] = "BluRay"
    elif re.search(r"(?:^|[^a-z0-9])(web[ ._-]?dl)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["source"] = "WEB-DL"
    elif re.search(r"(?:^|[^a-z0-9])(webrip|web[ ._-]?rip)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["source"] = "WEBRip"
    elif re.search(r"(?:^|[^a-z0-9])(hdtv)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["source"] = "HDTV"

    if re.search(r"(?:^|[^a-z0-9])(dolby[ ._-]?vision|dovi|dv)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["hdr"] = "Dolby Vision"
    elif re.search(r"(?:^|[^a-z0-9])(hdr10\+|hdr10plus)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["hdr"] = "HDR10+"
    elif re.search(r"(?:^|[^a-z0-9])(hdr10|hdr)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["hdr"] = "HDR"

    if re.search(r"(?:^|[^a-z0-9])(atmos)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["audio"] = "Atmos"
    elif re.search(r"(?:^|[^a-z0-9])(truehd)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["audio"] = "TrueHD"
    elif re.search(r"(?:dts[ ._-]?hd(?:[ ._-]?ma)?|dts[ ._-]?x)", text, re.IGNORECASE):
        meta["audio"] = "DTS-HD MA"
    elif re.search(r"(?:ddp|e[ ._-]?ac[ ._-]?3|dd\+)[ ._-]?5[ ._-]?1", text, re.IGNORECASE):
        meta["audio"] = "DDP 5.1"
    elif re.search(r"(?:ddp|e[ ._-]?ac[ ._-]?3|dd\+)", text, re.IGNORECASE):
        meta["audio"] = "DD+"
    elif re.search(r"(?:^|[^a-z0-9])(dts)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["audio"] = "DTS"
    elif re.search(r"(?:^|[^a-z0-9])(ac3|dd5\.?1)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["audio"] = "AC3"
    elif re.search(r"(?:^|[^a-z0-9])(aac)(?:$|[^a-z0-9])", text, re.IGNORECASE):
        meta["audio"] = "AAC"

    stem = re.sub(r"\.(mkv|mp4|avi|m4v|ts|wmv)$", "", text, flags=re.IGNORECASE).strip()
    if "-" in stem and " " not in stem.rsplit("-", 1)[-1]:
        grp = stem.rsplit("-", 1)[-1].strip()
        if grp and re.match(r"^[A-Za-z0-9]{2,20}$", grp) and grp.lower() not in (
            "1080p", "2160p", "720p", "480p", "x264", "x265", "h264", "h265",
            "hevc", "av1", "web", "dl", "hdr", "hdr10", "aac", "ac3", "dts", "ddp",
        ):
            meta["group"] = grp
    return meta


def _badges_from_parts(*parts: Tuple[str, str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen: set = set()
    for kind, value in parts:
        val = str(value or "").strip()
        if not val:
            continue
        key = val.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "label": val})
    return out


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
            "failed_swap_count": 0,
            "skipped_swap_count": 0,
            "cancelled_swap_count": 0,
            "not_swapped_count": 0,
            "history_count": 0,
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
    """Return current in-progress tasks and full historical fix/reclaim/swap log."""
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
        cancelling = bool(fix_job.get("cancelling"))
        in_progress.append({
            "kind": "fix",
            "id": "fixes-job",
            "title": "Library fixes",
            "state": "Stopping" if cancelling else "Running",
            "detail": detail,
            "progress_pct": pct,
            "saving_bytes": 0,
            "current_bytes": 0,
            "href_kind": "fixes",
            "cancellable": not cancelling,
            "cancel_confirm": "",
            "ts": now,
        })

    # 2. Replace / swap jobs (active, completed, failed, skipped, and cancelled — full log)
    raw_jobs = {}
    if store is not None:
        try:
            raw_jobs = store.replace_jobs() or {}
        except Exception:
            raw_jobs = {}

    active_swaps: List[tuple] = []
    history_swaps: List[Dict[str, Any]] = []
    swap_attention: List[Dict[str, Any]] = []
    swap_saved_bytes = 0
    swapped_count = 0
    failed_swap_count = 0
    skipped_swap_count = 0
    cancelled_swap_count = 0

    for item_id, raw_job in raw_jobs.items():
        if not isinstance(raw_job, dict):
            continue
        is_done = replace.swap_done(raw_job)
        st = str(raw_job.get("state") or "")
        item_key = str(item_id)
        if is_done:
            comp = replace.completed_job(raw_job)
            saved = max(0, int(comp.get("saved_bytes") or 0))
            cur = max(0, int(comp.get("current_bytes") or 0))
            new_b = max(0, int(comp.get("new_bytes") or 0))
            ts = int(comp.get("finished_at") or comp.get("updated") or comp.get("updated_at") or comp.get("at") or 0)
            swap_saved_bytes += saved
            swapped_count += 1
            history_swaps.append({
                "kind": "swap",
                "entry_kind": "swap",
                "detail_key": item_key,
                "id": item_key,
                "title": str(comp.get("title") or item_key),
                "outcome": "swapped",
                "status_label": "Swapped",
                "filter_bucket": "swapped",
                "tone": "ok",
                "saved_bytes": saved,
                "current_bytes": cur,
                "new_bytes": new_b,
                "detail": _redact_urls(str(comp.get("message") or "Swapped")),
                "ts": ts,
            })
            continue
        if st in ACTIVE_SWAP_STATES and (raw_job.get("background") or st in ("downloading", "grabbing", "importing")):
            pct = _swap_progress(raw_job)
            detail = _swap_detail(raw_job, st, pct)
            saving = max(0, int(raw_job.get("saved_bytes") or 0))
            cancellable = st in ("queued", "searching", "swapping", "downloading", "pending", "waiting") and not raw_job.get("import_pending")
            cancel_confirm = (
                "Cancel this download and remove it from the queue? Your original file will stay untouched."
                if st in ("downloading", "pending", "waiting") else ""
            )
            active_swaps.append((
                _SWAP_SORT_RANK.get(st, 99),
                str(raw_job.get("title") or item_key).lower(),
                {
                    "kind": "swap",
                    "entry_kind": "swap",
                    "detail_key": item_key,
                    "id": item_key,
                    "title": str(raw_job.get("title") or item_key),
                    "state": SWAP_STATE_LABEL.get(st, st.replace("_", " ").title()),
                    "detail": detail,
                    "progress_pct": pct,
                    "saving_bytes": saving,
                    "current_bytes": max(0, int(raw_job.get("current_bytes") or 0)),
                    "href_kind": "older" if raw_job.get("efficient") else "oversized",
                    "cancellable": cancellable,
                    "cancel_confirm": cancel_confirm,
                    "ts": int(raw_job.get("updated") or raw_job.get("updated_at") or raw_job.get("at") or raw_job.get("started_at") or 0),
                },
            ))
            continue
        if st in ("failed", "no_release", "cancelled"):
            if st == "no_release":
                outcome, status_label, tone = "skipped", "Skipped", "warn"
                skipped_swap_count += 1
            elif st == "cancelled":
                outcome, status_label, tone = "cancelled", "Cancelled", "muted"
                cancelled_swap_count += 1
            else:
                outcome, status_label, tone = "failed", "Failed", "error"
                failed_swap_count += 1
            ts = int(raw_job.get("finished_at") or raw_job.get("updated") or raw_job.get("updated_at") or raw_job.get("at") or 0)
            reason = _short_reason(raw_job, outcome)
            history_swaps.append({
                "kind": "swap",
                "entry_kind": "swap",
                "detail_key": item_key,
                "id": item_key,
                "title": str(raw_job.get("title") or item_key),
                "outcome": outcome,
                "status_label": status_label,
                "filter_bucket": "not_swapped",
                "tone": tone,
                "saved_bytes": 0,
                "current_bytes": max(0, int(raw_job.get("current_bytes") or 0)),
                "new_bytes": 0,
                "detail": reason,
                "dismissed": bool(raw_job.get("dismissed")),
                "ts": ts,
            })
            if st in ("failed", "no_release") and not raw_job.get("dismissed"):
                swap_attention.append({
                    "kind": "swap",
                    "id": item_key,
                    "title": str(raw_job.get("title") or item_key),
                    "state": "No release" if st == "no_release" else "Failed",
                    "detail": reason,
                    "ts": ts,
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
            "cancellable": False,
            "cancel_confirm": "",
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
            "cancellable": True,
            "cancel_confirm": "",
            "ts": now,
        })

    # 5. Reclaimed / deleted log (full history)
    reclaim_rows: List[Dict[str, Any]] = []
    if mode == "live" and store is not None:
        try:
            reclaim_rows = store.reclaim_log(limit=None) or []
        except Exception:
            reclaim_rows = []
    elif mode != "live":
        fixture_rows = list(removal.fixture_reclaim_log())
        for idx, frow in enumerate(fixture_rows):
            if isinstance(frow, dict):
                copy_row = dict(frow)
                copy_row.setdefault("_fixture_idx", idx)
                reclaim_rows.append(copy_row)
        if store is not None:
            try:
                reclaim_rows.extend(store.reclaim_log(limit=None) or [])
            except Exception:
                pass

    deleted_bytes = 0
    deleted_count = 0
    deleted_items: List[Dict[str, Any]] = []
    for idx, row in enumerate(reclaim_rows):
        if not isinstance(row, dict):
            continue
        size = max(0, int(row.get("bytes") or 0))
        deleted_bytes += size
        deleted_count += 1
        if row.get("log_id") is not None:
            detail_key = str(row["log_id"])
        elif row.get("_fixture_idx") is not None:
            detail_key = "fixture-%d" % int(row["_fixture_idx"])
        else:
            detail_key = "fixture-%d" % idx
        raw_kind = str(row.get("kind") or "").lower()
        media_kind = "show" if raw_kind in ("show", "season") else ("incomplete" if raw_kind == "incomplete" else "movie")
        deleted_items.append({
            "kind": "delete",
            "entry_kind": "delete",
            "detail_key": detail_key,
            "id": str(row.get("id") or ""),
            "media_kind": media_kind,
            "title": str(row.get("title") or row.get("id") or "Removed item"),
            "outcome": "deleted",
            "status_label": "Deleted",
            "filter_bucket": "deleted",
            "tone": "ok",
            "saved_bytes": size,
            "current_bytes": size,
            "new_bytes": 0,
            "detail": _format_reclaim_detail(row),
            "ts": int(row.get("ts") or 0),
        })

    reclaimed_recent = list(history_swaps) + deleted_items
    reclaimed_recent.sort(key=lambda r: (
        -int(r.get("ts") or 0),
        -int(r.get("saved_bytes") or 0),
        str(r.get("title") or "").lower(),
    ))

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

    not_swapped_count = failed_swap_count + skipped_swap_count + cancelled_swap_count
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
            "failed_swap_count": failed_swap_count,
            "skipped_swap_count": skipped_swap_count,
            "cancelled_swap_count": cancelled_swap_count,
            "not_swapped_count": not_swapped_count,
            "history_count": len(reclaimed_recent),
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


def _build_view_lookup(view: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    by_id: Dict[str, Dict[str, Any]] = {}
    by_title: Dict[str, Dict[str, Any]] = {}
    if not isinstance(view, dict):
        return by_id, by_title
    for entry in view.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or "")
        info = {
            "id": eid,
            "poster_key": eid,
            "kind": "show" if entry.get("kind") in ("show", "season") else "movie",
            "title": str(entry.get("title") or ""),
            "year": entry.get("year"),
            "quality": str(entry.get("quality") or ""),
            "codec": str(entry.get("codec") or ""),
            "bytes": int(entry.get("bytes") or 0),
            "path": str(entry.get("path") or ""),
            "links_src": entry.get("links_src") or {},
        }
        if eid:
            by_id[eid] = info
        tkey = info["title"].strip().lower()
        if tkey and tkey not in by_title:
            by_title[tkey] = info
        for season in entry.get("seasons") or []:
            if not isinstance(season, dict):
                continue
            sid = str(season.get("id") or "")
            if not sid:
                continue
            s_info = dict(info)
            s_info.update({
                "id": sid,
                "kind": "show",
                "quality": str(season.get("quality") or info["quality"]),
                "codec": str(season.get("codec") or info["codec"]),
                "bytes": int(season.get("bytes") or 0),
                "path": str(season.get("path") or info["path"]),
            })
            by_id[sid] = s_info
    for ov in view.get("oversized") or []:
        if not isinstance(ov, dict):
            continue
        oid = str(ov.get("id") or "")
        if oid and oid not in by_id:
            show_id = str(ov.get("show_id") or "")
            parent = by_id.get(show_id) if show_id else None
            by_id[oid] = {
                "id": oid,
                "poster_key": show_id or str(ov.get("poster_key") or oid),
                "kind": "show" if oid.startswith("season-") or ov.get("kind") in ("show", "season") else "movie",
                "title": str(ov.get("title") or ""),
                "year": ov.get("year") or (parent["year"] if parent else None),
                "quality": str(ov.get("quality") or ""),
                "codec": str(ov.get("codec") or ""),
                "bytes": int(ov.get("bytes") or 0),
                "path": str(ov.get("path") or ""),
                "links_src": ov.get("links_src") or (parent["links_src"] if parent else {}),
            }
    return by_id, by_title


def _service_row(svc_id: str, status: str, detail: str, ts: int = 0, inferred: bool = False) -> Dict[str, Any]:
    meta = _SERVICE_META.get(svc_id, {"name": svc_id.replace("_", " ").title(), "icon": "info"})
    label, tone = _SERVICE_STATUS_META.get(status, (status.replace("_", " ").title(), "muted"))
    return {
        "id": svc_id,
        "name": meta["name"],
        "icon": meta["icon"],
        "status": status,
        "status_label": label,
        "tone": tone,
        "detail": _redact_urls(detail),
        "ts": int(ts or 0),
        "formatted_time": _format_timestamp(int(ts or 0)),
        "inferred": bool(inferred),
    }


def _explain_not_swapped(job: Dict[str, Any], outcome: str, media_svc_label: str) -> Dict[str, Any]:
    raw_msg = _redact_urls(str(job.get("message") or "").strip())
    low = raw_msg.lower()
    can_add = bool(job.get("can_add"))
    search_summary = job.get("search_summary") if isinstance(job.get("search_summary"), dict) else None
    clean_summary: Optional[Dict[str, Any]] = None
    if search_summary:
        clean_summary = {
            "candidates_total": int(search_summary.get("candidates_total") or 0),
            "smaller_count": int(search_summary.get("smaller_count") or 0),
            "rejected_reasons": [_redact_urls(str(r)) for r in (search_summary.get("rejected_reasons") or []) if r],
            "best_rejected_title": _redact_urls(str(search_summary.get("best_rejected_title") or "")),
            "best_rejected_bytes": int(search_summary.get("best_rejected_bytes") or 0),
        }

    if can_add or "add this film to radarr" in low or "not in radarr" in low:
        title = "Not managed in Radarr yet"
        explanation = "This file is in Plex, so Headroom couldn't search for or import a smaller version automatically."
        next_step = "Add it to Radarr below, then retry the swap."
    elif "no hevc or av1" in low:
        title = "No HEVC or AV1 release found"
        explanation = "Headroom refused to downgrade to another H.264 release at the same resolution."
        next_step = "You can leave it as is, or try again later if new releases appear."
    elif "micro-encode" in low:
        title = "Only micro-encode releases available"
        explanation = "Smaller releases were found, but they came from aggressive low-quality micro-encode groups that noticeably hurt picture quality."
        next_step = "Headroom skipped them to preserve quality. Check again later or keep the original."
    elif "low-bitrate" in low:
        title = "Only low-bitrate releases available"
        explanation = "The smaller releases dropped below Headroom's minimum video bitrate threshold for this resolution."
        next_step = "Try again later when a healthier encode is available."
    elif "low-quality" in low:
        title = "No equivalent-quality release passed filters"
        explanation = "Available smaller releases scored negatively on your quality filters (such as CAM, TS, AI-upscaled, or bad audio tags)."
        next_step = "Headroom kept your original file rather than degrading quality."
    elif "no smaller release" in low or (outcome == "skipped" and not raw_msg):
        title = "No smaller release found"
        explanation = "%s searched your indexers but didn't find a smaller release that matched this title's resolution and quality." % media_svc_label
        next_step = "This title is hidden from active savings estimates until the file changes or you try again."
    elif "grab failed" in low:
        title = "Indexer or download grab failed"
        explanation = "%s rejected or failed to hand off the selected release to your download client." % media_svc_label
        next_step = "Check %s and your download client, then try the swap again." % media_svc_label
    elif "download failed" in low:
        title = "Download did not finish"
        explanation = "The replacement download failed or stalled before completing, so no import occurred."
        next_step = "Try the swap again to search for another release."
    elif "could not be imported" in low or "import could not be confirmed" in low or "did not finish" in low:
        title = "Replacement could not be imported"
        explanation = "A replacement downloaded, but %s couldn't safely confirm or complete the import." % media_svc_label
        next_step = "Check the %s Activity queue before retrying." % media_svc_label
    elif "restarted" in low:
        title = "Interrupted by a restart"
        explanation = "Headroom restarted while starting this swap, so it stopped rather than leaving a partial state."
        next_step = "Check %s first, then try the swap again if needed." % media_svc_label
    elif "24 hours" in low:
        title = "Queue timeout"
        explanation = "This swap waited in the queue for more than 24 hours without starting."
        next_step = "Start the swap again whenever you're ready."
    elif "took too long" in low or "timed out" in low:
        title = "Search timed out"
        explanation = "The indexer search took longer than allowed and was stopped."
        next_step = "Try again in a moment when indexers are less busy."
    elif outcome == "cancelled":
        title = "Swap was cancelled"
        explanation = raw_msg or "You cancelled this swap before the original file was replaced."
        next_step = "Start the swap again whenever you're ready."
    elif outcome == "skipped":
        title = raw_msg or "No suitable swap found"
        explanation = "Headroom didn't grab a replacement so your original quality stayed intact."
        next_step = "You can try searching again later."
    else:
        title = "Swap could not finish"
        explanation = raw_msg or "An error stopped this swap before the original file was replaced."
        next_step = "Check %s and try the swap again." % media_svc_label

    return {
        "title": title,
        "explanation": explanation,
        "original_status": "Your original file is still in place and untouched.",
        "next_step": next_step,
        "raw_message": raw_msg,
        "search_summary": clean_summary,
    }


def _swap_detail_payload(cfg, store, view, item_id: str, raw_job: Dict[str, Any]) -> Dict[str, Any]:
    by_id, by_title = _build_view_lookup(view)
    title = str(raw_job.get("title") or item_id)
    v_info = by_id.get(item_id) or by_title.get(title.strip().lower())
    is_tv = item_id.startswith(("season-", "show-")) or (bool(v_info) and v_info["kind"] == "show")
    media_kind = "show" if is_tv else "movie"
    media_label = "TV Show" if is_tv else "Movie"
    media_svc = "sonarr" if is_tv else "radarr"
    media_svc_label = "Sonarr" if is_tv else "Radarr"

    is_done = replace.swap_done(raw_job)
    st = str(raw_job.get("state") or "")
    if is_done:
        comp = replace.completed_job(raw_job)
        outcome = "swapped"
        status_label = "Swapped"
        tone = "ok"
        headline = _redact_urls(str(comp.get("message") or "Swapped"))
    elif st == "failed":
        comp = raw_job
        outcome = "failed"
        status_label = "Failed"
        tone = "error"
        headline = _short_reason(raw_job, "failed")
    elif st == "no_release":
        comp = raw_job
        outcome = "skipped"
        status_label = "Skipped"
        tone = "warn"
        headline = _short_reason(raw_job, "skipped")
    elif st == "cancelled":
        comp = raw_job
        outcome = "cancelled"
        status_label = "Cancelled"
        tone = "muted"
        headline = _short_reason(raw_job, "cancelled")
    else:
        comp = raw_job
        outcome = "in_progress"
        status_label = SWAP_STATE_LABEL.get(st, st.replace("_", " ").title() or "Running")
        tone = "live"
        headline = _swap_detail(raw_job, st, _swap_progress(raw_job))

    swap_flag = bool(raw_job.get("swap"))
    efficient_flag = bool(raw_job.get("efficient"))
    swap_mode = str(raw_job.get("swap_mode") or ("older" if (efficient_flag and not swap_flag) else "oversized"))
    swap_type_label = "Older format swap" if swap_mode == "older" else "Oversized swap"

    started_ts = int(raw_job.get("started_at") or raw_job.get("at") or 0)
    finished_ts = int(comp.get("finished_at") or raw_job.get("updated") or raw_job.get("updated_at") or started_ts or 0)
    display_ts = finished_ts if outcome != "in_progress" else int(raw_job.get("updated") or started_ts or 0)

    guid_info = _sanitize_guid(raw_job.get("guid"))
    raw_rel_title = _redact_urls(str(raw_job.get("release_title") or "").strip())
    if raw_rel_title.lower() == "smaller episode releases":
        release_name = raw_rel_title
    else:
        release_name = raw_rel_title or guid_info["name"]
    rel_meta = _parse_release_meta(release_name)

    before_bytes = max(0, int(comp.get("current_bytes") or raw_job.get("current_bytes") or (v_info["bytes"] if v_info and outcome != "swapped" else 0)))
    new_bytes = max(0, int(comp.get("new_bytes") or raw_job.get("new_bytes") or 0))
    rel_bytes = max(0, int(raw_job.get("release_bytes") or 0))
    saved_bytes = max(0, int(comp.get("saved_bytes") or 0)) if outcome == "swapped" else 0
    if outcome == "swapped" and not new_bytes and rel_bytes:
        new_bytes = rel_bytes
    if outcome == "swapped" and before_bytes > 0 and new_bytes > 0 and before_bytes > new_bytes:
        saved_bytes = before_bytes - new_bytes

    after_bytes = new_bytes if outcome == "swapped" else (rel_bytes if outcome == "in_progress" else before_bytes)
    pct_smaller = 0
    bar_before_pct = 100 if before_bytes > 0 else 0
    bar_after_pct = 0
    if outcome in ("swapped", "in_progress") and before_bytes > 0 and after_bytes > 0:
        if after_bytes < before_bytes:
            pct_smaller = max(1, min(99, int(round((before_bytes - after_bytes) * 100.0 / before_bytes))))
        bar_after_pct = max(4, min(100, int(round(after_bytes * 100.0 / before_bytes))))

    orig_path = str(raw_job.get("original_path") or (v_info["path"] if v_info else "") or "")
    orig_basename = os.path.basename(orig_path) if orig_path else ""
    orig_meta = _parse_release_meta(orig_basename)
    orig_quality = str(raw_job.get("original_quality") or (v_info["quality"] if v_info and outcome != "swapped" else "") or "")
    orig_codec = str(raw_job.get("original_codec") or (v_info["codec"] if v_info and outcome != "swapped" else "") or "")
    before_badges = _badges_from_parts(
        ("res", orig_meta.get("resolution") or ""),
        ("codec", orig_codec or orig_meta.get("codec") or ""),
        ("quality", orig_quality),
        ("hdr", orig_meta.get("hdr") or ""),
        ("audio", orig_meta.get("audio") or ""),
        ("group", orig_meta.get("group") or ""),
    )

    after_badges = _badges_from_parts(
        ("res", str(raw_job.get("release_resolution") or rel_meta.get("resolution") or "")),
        ("codec", str(raw_job.get("release_codec") or rel_meta.get("codec") or "")),
        ("quality", str(raw_job.get("release_quality") or rel_meta.get("source") or "")),
        ("hdr", rel_meta.get("hdr") or ""),
        ("audio", rel_meta.get("audio") or ""),
        ("group", str(raw_job.get("release_group") or rel_meta.get("group") or "")),
    )
    if outcome == "swapped" and not after_badges and v_info:
        after_badges = _badges_from_parts(
            ("codec", v_info.get("codec") or ""),
            ("quality", v_info.get("quality") or ""),
        )

    comparison = {
        "before": {
            "label": "Current file (kept)" if outcome in ("failed", "skipped", "cancelled") else "Original file",
            "size_bytes": before_bytes,
            "name": orig_basename,
            "badges": before_badges,
        },
        "after": {
            "label": "Replacement in library" if outcome == "swapped" else ("Selected release" if outcome == "in_progress" else "Attempted release"),
            "size_bytes": new_bytes if outcome == "swapped" else rel_bytes,
            "release_name": release_name,
            "badges": after_badges,
            "kept_original": outcome in ("failed", "skipped", "cancelled"),
        },
        "saved_bytes": saved_bytes if outcome == "swapped" else (max(0, int(raw_job.get("saved_bytes") or 0)) if outcome == "in_progress" else 0),
        "pct_smaller": pct_smaller,
        "bar_before_pct": bar_before_pct,
        "bar_after_pct": bar_after_pct,
    }

    # Services list: prefer persisted audit records; fall back honestly for legacy records.
    recorded = raw_job.get("services") if isinstance(raw_job.get("services"), dict) else {}
    services: List[Dict[str, Any]] = []
    seen_svcs: set = set()
    for svc_id in _SERVICE_ORDER:
        if svc_id in recorded and isinstance(recorded[svc_id], dict):
            rec = recorded[svc_id]
            services.append(_service_row(
                svc_id,
                str(rec.get("status") or "not_recorded"),
                str(rec.get("detail") or ""),
                int(rec.get("ts") or 0),
                inferred=False,
            ))
            seen_svcs.add(svc_id)

    tr_relevant = bool(
        (cfg is not None and getattr(cfg, "tr_enabled", False))
        or raw_job.get("downloads")
        or raw_job.get("removed_downloads")
        or raw_job.get("download_status")
    )
    if media_svc not in seen_svcs:
        if outcome == "swapped":
            services.append(_service_row(media_svc, "updated", "Imported replacement and removed old file", finished_ts, inferred=True))
        elif outcome == "skipped":
            det = "Not in Radarr yet" if raw_job.get("can_add") else "Searched indexers — no suitable release grabbed"
            services.append(_service_row(media_svc, "checked", det, finished_ts, inferred=True))
        elif outcome == "failed":
            services.append(_service_row(media_svc, "failed", _short_reason(raw_job, "failed"), finished_ts, inferred=True))
        else:
            services.append(_service_row(media_svc, "pending", "Swap currently %s" % status_label.lower(), display_ts, inferred=True))
        seen_svcs.add(media_svc)

    if tr_relevant and "transmission" not in seen_svcs:
        if outcome == "swapped":
            if raw_job.get("removed_downloads"):
                services.append(_service_row("transmission", "updated", "Downloaded replacement and cleaned up old torrent", finished_ts, inferred=True))
            elif raw_job.get("downloads") or raw_job.get("download_status"):
                services.append(_service_row("transmission", "updated", "Downloaded replacement release", finished_ts, inferred=True))
            else:
                services.append(_service_row("transmission", "not_recorded", "Not recorded for earlier swaps", 0, inferred=True))
        elif outcome == "skipped":
            services.append(_service_row("transmission", "unchanged", "No download started", finished_ts, inferred=True))
        elif outcome == "in_progress":
            dl_pct = _swap_progress(raw_job)
            det = ("Downloading · %d%%" % dl_pct) if dl_pct is not None else "Waiting on download"
            services.append(_service_row("transmission", "pending", det, display_ts, inferred=True))
        else:
            services.append(_service_row("transmission", "not_recorded", "Not recorded for earlier swaps", 0, inferred=True))
        seen_svcs.add("transmission")

    if "plex" not in seen_svcs:
        if outcome in ("skipped", "failed"):
            services.append(_service_row("plex", "unchanged", "Library file untouched", finished_ts, inferred=True))
        elif outcome == "in_progress":
            services.append(_service_row("plex", "pending", "Will refresh after replacement imports", 0, inferred=True))
        else:
            services.append(_service_row("plex", "not_recorded", "Not recorded for earlier swaps", 0, inferred=True))
        seen_svcs.add("plex")

    if "headroom" not in seen_svcs:
        if outcome == "swapped":
            services.append(_service_row("headroom", "updated", "Recorded swap and updated library cache", finished_ts, inferred=True))
        elif outcome == "skipped":
            services.append(_service_row("headroom", "updated", "Marked as checked; excluded from active estimates", finished_ts, inferred=True))
        elif outcome == "failed":
            services.append(_service_row("headroom", "updated", "Recorded failure; original file kept", finished_ts, inferred=True))
        else:
            services.append(_service_row("headroom", "pending", "Tracking swap progress", display_ts, inferred=True))
        seen_svcs.add("headroom")

    order_index = {sid: idx for idx, sid in enumerate(_SERVICE_ORDER)}
    services.sort(key=lambda r: order_index.get(r["id"], 99))

    # Timeline milestones (Layer 3)
    timeline: List[Dict[str, Any]] = []
    if started_ts:
        timeline.append({
            "label": "Queued",
            "detail": swap_type_label,
            "ts": started_ts,
            "formatted_time": _format_timestamp(started_ts),
            "tone": "muted",
        })
    search_sum = raw_job.get("search_summary") if isinstance(raw_job.get("search_summary"), dict) else None
    if search_sum:
        total_c = int(search_sum.get("candidates_total") or 0)
        smaller_c = int(search_sum.get("smaller_count") or 0)
        timeline.append({
            "label": "Searched indexers",
            "detail": "%d release%s found · %d smaller" % (total_c, "" if total_c == 1 else "s", smaller_c),
            "ts": finished_ts if outcome == "skipped" else 0,
            "formatted_time": _format_timestamp(finished_ts if outcome == "skipped" else 0),
            "tone": "muted",
        })
    grabbed_ts = int(raw_job.get("grabbed_at") or 0)
    if grabbed_ts:
        timeline.append({
            "label": "Release grabbed",
            "detail": release_name or "Replacement sent to download client",
            "ts": grabbed_ts,
            "formatted_time": _format_timestamp(grabbed_ts),
            "tone": "live",
        })
    attempts = int(raw_job.get("attempt") or 0)
    tried = raw_job.get("tried") if isinstance(raw_job.get("tried"), list) else []
    import_retries = int(raw_job.get("import_retries") or 0)
    if attempts > 1 or len(tried) > 1 or import_retries > 0 or raw_job.get("recovered"):
        bits = []
        if attempts > 1:
            bits.append("Attempt %d" % attempts)
        if len(tried) > 1:
            bits.append("%d releases tried" % len(tried))
        if import_retries > 0:
            bits.append("%d import check%s" % (import_retries, "" if import_retries == 1 else "s"))
        if raw_job.get("recovered"):
            bits.append("Recovered after retry")
        timeline.append({
            "label": "Retries & checks",
            "detail": " · ".join(bits),
            "ts": 0,
            "formatted_time": "",
            "tone": "muted",
        })
    if outcome == "swapped":
        timeline.append({
            "label": "Completed",
            "detail": headline,
            "ts": finished_ts,
            "formatted_time": _format_timestamp(finished_ts),
            "tone": "ok",
        })
    elif outcome == "skipped":
        timeline.append({
            "label": "Skipped",
            "detail": headline,
            "ts": finished_ts,
            "formatted_time": _format_timestamp(finished_ts),
            "tone": "warn",
        })
    elif outcome == "failed":
        timeline.append({
            "label": "Failed",
            "detail": headline,
            "ts": finished_ts,
            "formatted_time": _format_timestamp(finished_ts),
            "tone": "error",
        })
    plex_rec = recorded.get("plex") if isinstance(recorded.get("plex"), dict) else None
    if plex_rec and plex_rec.get("status") == "updated":
        plex_ts = int(plex_rec.get("ts") or 0)
        timeline.append({
            "label": "Plex refreshed",
            "detail": _redact_urls(str(plex_rec.get("detail") or "Library refreshed")),
            "ts": plex_ts,
            "formatted_time": _format_timestamp(plex_ts),
            "tone": "ok",
        })

    # Per-episode breakdown for multi-episode TV swaps (sanitized!)
    episodes: List[Dict[str, Any]] = []
    for ep in raw_job.get("episode_releases") or []:
        if not isinstance(ep, dict):
            continue
        ep_guid = _sanitize_guid(ep.get("guid"))
        ep_title = _redact_urls(str(ep.get("title") or ep_guid["name"] or ""))
        episodes.append({
            "episode_id": ep.get("episode_id"),
            "title": ep_title or "Episode release",
            "infohash": ep_guid["infohash"],
        })

    # Layer 3 technical details (zero secrets/passkeys)
    technical: List[Dict[str, Any]] = [
        {"label": "Item ID", "value": item_id, "mono": True, "breakable": False},
        {"label": "Swap type", "value": swap_type_label, "mono": False, "breakable": False},
        {"label": "State", "value": st or ("grabbed" if is_done else "unknown"), "mono": True, "breakable": False},
    ]
    if release_name:
        technical.append({"label": "Release", "value": release_name, "mono": True, "breakable": True})
    if raw_job.get("release_indexer"):
        technical.append({"label": "Indexer", "value": str(raw_job["release_indexer"]), "mono": False, "breakable": False})
    if raw_job.get("release_group"):
        technical.append({"label": "Release group", "value": str(raw_job["release_group"]), "mono": True, "breakable": False})
    if raw_job.get("release_cf_score") is not None and raw_job.get("release_cf_score") != "":
        technical.append({"label": "Custom format score", "value": str(raw_job["release_cf_score"]), "mono": True, "breakable": False})
    if raw_job.get("release_seeders") is not None and raw_job.get("release_seeders") != "":
        technical.append({"label": "Seeders", "value": str(raw_job["release_seeders"]), "mono": True, "breakable": False})
    if before_bytes:
        technical.append({"label": "Before (bytes)", "value": f"{before_bytes:,}", "mono": True, "breakable": False})
    if outcome == "swapped" and new_bytes:
        technical.append({"label": "After (bytes)", "value": f"{new_bytes:,}", "mono": True, "breakable": False})
    elif rel_bytes:
        technical.append({"label": "Release (bytes)", "value": f"{rel_bytes:,}", "mono": True, "breakable": False})
    if saved_bytes:
        technical.append({"label": "Saved (bytes)", "value": f"{saved_bytes:,}", "mono": True, "breakable": False})
    if orig_path:
        technical.append({"label": "File path", "value": orig_path, "mono": True, "breakable": True})
    if attempts or import_retries:
        technical.append({"label": "Attempts / retries", "value": "%d attempt%s · %d import check%s" % (
            max(1, attempts), "" if max(1, attempts) == 1 else "s",
            import_retries, "" if import_retries == 1 else "s",
        ), "mono": False, "breakable": False})
    if guid_info["infohash"]:
        technical.append({"label": "Infohash", "value": "btih:" + guid_info["infohash"] + "…", "mono": True, "breakable": False})
    if raw_job.get("dismissed"):
        technical.append({"label": "Dismissed", "value": "Yes (still kept in full log)", "mono": False, "breakable": False})
    if raw_job.get("message"):
        technical.append({"label": "Status message", "value": _redact_urls(str(raw_job["message"])), "mono": False, "breakable": True})

    why = _explain_not_swapped(raw_job, outcome, media_svc_label) if outcome in ("failed", "skipped", "cancelled") else None
    can_cancel = (
        outcome == "in_progress"
        and st in ("queued", "searching", "swapping", "downloading", "pending", "waiting")
        and not raw_job.get("import_pending")
    )
    cancel_confirm = (
        "Cancel this download and remove it from the queue? Your original file will stay untouched."
        if can_cancel and st in ("downloading", "pending", "waiting") else ""
    )

    return {
        "entry_kind": "swap",
        "detail_key": item_id,
        "id": item_id,
        "title": title,
        "media_kind": media_kind,
        "media_label": media_label,
        "year": v_info.get("year") if v_info else None,
        "subtitle": " · ".join(x for x in (media_label, str(v_info["year"]) if (v_info and v_info.get("year")) else "", swap_type_label) if x),
        "swap_type_label": swap_type_label,
        "outcome": outcome,
        "status_label": status_label,
        "tone": tone,
        "headline": headline,
        "ts": display_ts,
        "formatted_time": _format_timestamp(display_ts),
        "is_live": outcome == "in_progress",
        "progress_pct": _swap_progress(raw_job) if outcome == "in_progress" else None,
        "poster_key": v_info["poster_key"] if v_info else "",
        "links_src": v_info["links_src"] if v_info else {},
        "actions": {
            "can_retry": outcome in ("failed", "skipped", "cancelled") and not raw_job.get("can_add"),
            "can_add": bool(raw_job.get("can_add")),
            "can_cancel": can_cancel,
            "cancel_confirm": cancel_confirm,
            "swap_flag": swap_flag,
            "efficient_flag": efficient_flag,
        },
        "why": why,
        "comparison": comparison,
        "services": services,
        "services_updated_count": sum(1 for s in services if s["status"] == "updated"),
        "timeline": timeline,
        "episodes": episodes,
        "technical": technical,
    }


def _delete_detail_payload(cfg, view, detail_key: str, row: Dict[str, Any]) -> Dict[str, Any]:
    by_id, by_title = _build_view_lookup(view)
    item_id = str(row.get("id") or "")
    title = str(row.get("title") or item_id or "Removed item")
    v_info = by_id.get(item_id) or by_title.get(title.strip().lower())
    raw_kind = str(row.get("kind") or "").lower()
    if raw_kind in ("show", "season"):
        media_kind = "show"
        media_label = "TV Show"
    elif raw_kind == "incomplete":
        media_kind = "incomplete"
        media_label = "Incomplete download"
    else:
        media_kind = "movie"
        media_label = "Movie"

    size = max(0, int(row.get("bytes") or 0))
    ts = int(row.get("ts") or 0)
    action = str(row.get("action") or "").strip()
    detail_line = _format_reclaim_detail(row)
    raw_path = str(row.get("path") or (v_info["path"] if v_info else "") or "")
    basename = os.path.basename(raw_path) if raw_path else ""
    parsed_meta = _parse_release_meta(basename)
    badges = _badges_from_parts(
        ("res", parsed_meta.get("resolution") or ""),
        ("codec", str(row.get("codec") or parsed_meta.get("codec") or "")),
        ("quality", str(row.get("quality") or parsed_meta.get("source") or "")),
    )

    recorded = row.get("services") if isinstance(row.get("services"), dict) else {}
    services: List[Dict[str, Any]] = []
    seen_svcs: set = set()
    for svc_id in _SERVICE_ORDER:
        if svc_id in recorded and isinstance(recorded[svc_id], dict):
            rec = recorded[svc_id]
            services.append(_service_row(
                svc_id,
                str(rec.get("status") or "not_recorded"),
                str(rec.get("detail") or ""),
                int(rec.get("ts") or ts),
                inferred=False,
            ))
            seen_svcs.add(svc_id)

    if not services:
        if action == "radarr":
            services.append(_service_row("radarr", "updated", "Deleted movie and files", ts, inferred=True))
            services.append(_service_row("plex", "not_recorded", "Not recorded for earlier deletions", 0, inferred=True))
        elif action in ("sonarr_series", "sonarr_seasons"):
            services.append(_service_row("sonarr", "updated", detail_line, ts, inferred=True))
            services.append(_service_row("plex", "not_recorded", "Not recorded for earlier deletions", 0, inferred=True))
        elif action == "delete_partial":
            services.append(_service_row("filesystem", "updated", "Deleted incomplete file from disk", ts, inferred=True))
        else:
            services.append(_service_row("filesystem", "updated", detail_line, ts, inferred=True))
            services.append(_service_row("plex", "not_recorded", "Not recorded for earlier deletions", 0, inferred=True))
        services.append(_service_row("headroom", "updated", "Removed from library view", ts, inferred=True))

    order_index = {sid: idx for idx, sid in enumerate(_SERVICE_ORDER)}
    services.sort(key=lambda r: order_index.get(r["id"], 99))

    technical: List[Dict[str, Any]] = [
        {"label": "Log ID", "value": str(row.get("log_id") if row.get("log_id") is not None else detail_key), "mono": True, "breakable": False},
        {"label": "Item ID", "value": item_id or "—", "mono": True, "breakable": False},
        {"label": "Action", "value": action or "delete", "mono": True, "breakable": False},
        {"label": "Space freed (bytes)", "value": f"{size:,}", "mono": True, "breakable": False},
    ]
    seasons = int(row.get("seasons") or 0)
    if seasons > 0:
        technical.append({"label": "Seasons removed", "value": str(seasons), "mono": True, "breakable": False})
    if raw_path:
        technical.append({"label": "File path", "value": raw_path, "mono": True, "breakable": True})

    year = row.get("year") or (v_info.get("year") if v_info else None)
    return {
        "entry_kind": "delete",
        "detail_key": detail_key,
        "id": item_id,
        "title": title,
        "media_kind": media_kind,
        "media_label": media_label,
        "year": year,
        "subtitle": " · ".join(x for x in (media_label, str(year) if year else "", detail_line) if x),
        "swap_type_label": detail_line,
        "outcome": "deleted",
        "status_label": "Deleted",
        "tone": "ok",
        "headline": detail_line,
        "ts": ts,
        "formatted_time": _format_timestamp(ts),
        "is_live": False,
        "progress_pct": None,
        "poster_key": "",
        "links_src": {},
        "actions": {"can_retry": False, "can_add": False, "swap_flag": False, "efficient_flag": False},
        "why": None,
        "comparison": {
            "before": {
                "label": "Removed item",
                "size_bytes": size,
                "name": basename,
                "badges": badges,
            },
            "after": {
                "label": "After deletion",
                "size_bytes": 0,
                "release_name": "",
                "badges": [],
                "kept_original": False,
            },
            "saved_bytes": size,
            "pct_smaller": 100 if size > 0 else 0,
            "bar_before_pct": 100 if size > 0 else 0,
            "bar_after_pct": 0,
        },
        "services": services,
        "services_updated_count": sum(1 for s in services if s["status"] == "updated"),
        "timeline": [
            {
                "label": "Removed",
                "detail": detail_line,
                "ts": ts,
                "formatted_time": _format_timestamp(ts),
                "tone": "ok",
            }
        ],
        "episodes": [],
        "technical": technical,
    }


def item_detail(cfg, store, view, entry_kind: str, detail_key: str, mode: str = "live") -> Optional[Dict[str, Any]]:
    """Build a complete, secret-redacted progressive-disclosure detail payload for a swap or delete."""
    kind = str(entry_kind or "").strip().lower()
    key = str(detail_key or "").strip()
    if not key:
        return None
    if kind == "swap":
        if store is None:
            return None
        try:
            jobs = store.replace_jobs() or {}
        except Exception:
            return None
        raw_job = jobs.get(key)
        if not isinstance(raw_job, dict):
            return None
        return _swap_detail_payload(cfg, store, view, key, raw_job)
    if kind == "delete":
        row: Optional[Dict[str, Any]] = None
        if key.startswith("fixture-") and mode != "live":
            try:
                idx = int(key.split("-", 1)[1])
                flog = removal.fixture_reclaim_log()
                if 0 <= idx < len(flog) and isinstance(flog[idx], dict):
                    row = dict(flog[idx])
            except (TypeError, ValueError):
                return None
        elif store is not None:
            try:
                row = store.reclaim_log_one(int(key))
            except (TypeError, ValueError):
                return None
        if not isinstance(row, dict):
            return None
        return _delete_detail_payload(cfg, view, key, row)
    return None
