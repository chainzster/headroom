"""The Headroom library UI: fixtures for tests, live services when configured."""

from __future__ import annotations

import hashlib
import logging
import hmac
import os
import secrets

from flask import (Blueprint, abort, current_app, g, jsonify, redirect, render_template,
                   request, session, url_for)
from markupsafe import Markup, escape

from .. import __version__, activity, alerts, auth as auth_mod, fixes, library, push, removal, replace, snapshots
from ..servarr import ServiceError
from . import model

bp = Blueprint("preview", __name__)
log = logging.getLogger("headroom.preview")

STATES = ("ready", "loading", "empty", "error")
PAGES = {
    "overview": "preview/overview.html",
    "reclaim": "preview/reclaim.html",
    "oversized": "preview/oversized.html",
    "storage": "preview/storage.html",
    "activity": "preview/activity.html",
}


def _state():
    value = (request.args.get("state") or "ready").strip().lower()
    return value if value in STATES else "ready"


def _cfg():
    return current_app.config["HEADROOM_CFG"]


def _store():
    return current_app.config.get("HEADROOM_STORE")


def _thresholds():
    cfg = _cfg()
    return {"warning": cfg.warning, "high": cfg.high, "critical": cfg.critical}


def _level(percent):
    from ..app import level_for
    return level_for(percent, _cfg())


def _poster_url(entry_id):
    return url_for("preview.art", entry_id=entry_id)


def csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def _json_dict() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _check_csrf() -> bool:
    sent = request.headers.get("X-CSRF-Token") or ""
    if not sent and request.is_json:
        sent = str(_json_dict().get("csrf") or "")
    if not sent:
        sent = str(request.form.get("csrf") or "")
    expected = session.get("csrf") or ""
    return bool(expected) and hmac.compare_digest(sent, expected)


def _prepare():
    cfg = _cfg()
    try:
        mode = library.activate(cfg, _store())
        library.maybe_ui_refresh(cfg, _store())
        return mode, None
    except library.LibraryError as exc:
        model.clear_runtime()
        model.set_live(library.source_of(cfg) == "live")
        return library.source_of(cfg), str(exc)


def _decorate_look(look, links, entries=None):
    look = json_copy(look)
    by_id = {}
    by_title = {}
    by_path = {}
    for entry in entries or []:
        info = (entry.get("poster_url"), entry.get("kind") or "movie", entry.get("show_status") or "")
        eid = str(entry.get("id") or "")
        if eid:
            by_id[eid] = info
        for season in entry.get("seasons") or []:
            sid = str(season.get("id") or "")
            if sid:
                by_id[sid] = info
        title_key = str(entry.get("title") or "").strip().lower()
        if title_key and title_key not in by_title:
            by_title[title_key] = info
        for raw_path in [entry.get("path") or ""] + list(entry.get("files") or []):
            norm = str(raw_path or "").rstrip("/").lower()
            if norm:
                by_path[norm] = info
                parent = os.path.dirname(norm)
                if parent and parent not in by_path:
                    by_path[parent] = info
    def _decorate_look_row(item):
        row = dict(item)
        item_id = str(row.get("id") or "")
        is_season = item_id.startswith("season-")
        lookup = by_id.get(item_id) or (by_id.get(str(row.get("show_id") or "")) if row.get("show_id") else None)
        if not lookup and row.get("title"):
            lookup = by_title.get(str(row.get("title") or "").strip().lower())
        kind = "show" if is_season else (row.get("kind") or (lookup[1] if lookup else "movie"))
        if kind == "season":
            kind = "show"
        row["kind"] = kind
        poster_url = lookup[0] if lookup else None
        if not poster_url and row.get("poster_key"):
            poster_url = _poster_url(row.get("poster_key"))
        row["poster_url"] = poster_url
        row["show_status"] = row.get("show_status") or (lookup[2] if lookup else "")
        row["links"] = model.entry_links({"kind": kind, "links_src": row.get("links_src") or {}}, links)
        return row

    for key in ("h264", "uhd"):
        if key in look and isinstance(look[key], dict):
            look[key]["items"] = [_decorate_look_row(item) for item in (look[key].get("items") or [])]
            if look[key].get("checked"):
                look[key]["checked"] = [_decorate_look_row(item) for item in (look[key].get("checked") or [])]
            if look[key].get("attempted"):
                look[key]["attempted"] = [_decorate_look_row(item) for item in (look[key].get("attempted") or [])]
            if look[key].get("ignored"):
                look[key]["ignored"] = [_decorate_look_row(item) for item in (look[key].get("ignored") or [])]
    if "duplicates" in look and isinstance(look["duplicates"], dict):
        dup_items = []
        for item in look["duplicates"].get("items") or []:
            row = dict(item)
            is_tv = row.get("media") == "tv" or str(row.get("id") or "").startswith("tvcopy-")
            lookup = None
            for cand_path in (row.get("kept_path"), row.get("path")):
                norm = str(cand_path or "").rstrip("/").lower()
                if not norm:
                    continue
                lookup = by_path.get(norm) or by_path.get(os.path.dirname(norm))
                if lookup:
                    break
            if not lookup and row.get("title"):
                base_title = str(row.get("title") or "").split(" · ", 1)[0].strip().lower()
                lookup = by_title.get(base_title)
            row["kind"] = "show" if is_tv else (lookup[1] if lookup else "movie")
            row["poster_url"] = lookup[0] if lookup else None
            row["show_status"] = lookup[2] if lookup else ""
            dup_items.append(row)
        look["duplicates"]["items"] = dup_items
    return look


def json_copy(value):
    import json
    return json.loads(json.dumps(value))


def _copy_entries(entries):
    out = []
    for entry in entries or []:
        row = dict(entry)
        if "seasons" in row and isinstance(row["seasons"], list):
            row["seasons"] = [dict(s) for s in row["seasons"]]
        out.append(row)
    return out


def _prefix_avatars(watchers, prefix):
    if not watchers:
        return watchers
    cfg = _cfg()
    live = library.source_of(cfg) == "live"
    out = []
    for w in watchers:
        if isinstance(w, dict):
            av = w.get("avatar") or ""
            if isinstance(av, str) and av.startswith("/avatar/"):
                uid = av[len("/avatar/"):]
                if live and not library.has_avatar(cfg, uid):
                    w = dict(w)
                    w["avatar"] = ""
                elif prefix:
                    w = dict(w)
                    w["avatar"] = prefix + av
        out.append(w)
    return out


def _prefix_entry_avatars(entries):
    prefix = (request.script_root or "").rstrip("/")
    for entry in entries or []:
        if entry.get("watchers"):
            entry["watchers"] = _prefix_avatars(entry["watchers"], prefix)


def _apply_keeps(entries):
    stored = library.load_keeps(_cfg(), _store())
    library.apply_keeps(entries, stored)
    if library.source_of(_cfg()) == "fixture":
        gone = removal.fixture_removed()
        entries[:] = [entry for entry in entries if entry["id"] not in gone]
        for entry in entries:
            if entry.get("seasons"):
                entry["seasons"] = [s for s in entry["seasons"] if s["id"] not in gone]


def _kept_id_set(entries):
    kept = {str(entry["id"]) for entry in (entries or []) if entry.get("kept") and entry.get("id")}
    for entry in entries or []:
        if entry.get("kept"):
            for season in entry.get("seasons") or []:
                if season.get("id"):
                    kept.add(str(season["id"]))
    store = _store()
    kept.update(str(i) for i in (library.load_keeps(_cfg(), store) or []) if i)
    if store is not None:
        kept.update(str(i) for i in (store.swap_ignored() or {}).keys() if i)
        kept.update(str(i) for i in (store.fix_ignored() or {}).keys() if i)
    if library.source_of(_cfg()) != "live":
        kept.update(str(i) for i in (fixes._FIXTURE_IGNORED or {}).keys() if i)
    return kept


def _is_row_kept(row, kept_ids):
    if not row or not kept_ids:
        return False
    item_id = str(row.get("id") or "")
    if item_id and item_id in kept_ids:
        return True
    if item_id.startswith("season-"):
        parts = item_id.split("-")
        if len(parts) == 3 and ("show-%s" % parts[1]) in kept_ids:
            return True
    for ref_key in ("show_id", "entry_id"):
        ref = str(row.get(ref_key) or "")
        if ref and ref in kept_ids:
            return True
    return False


def _without_kept(rows, entries, kept_ids=None):
    kept = kept_ids if kept_ids is not None else _kept_id_set(entries)
    return [row for row in (rows or []) if not _is_row_kept(row, kept)]


def _align_disk_totals(data):
    """Header, category bar and chart all use the latest disk reading."""
    store = _store()
    if store is None or library.source_of(_cfg()) != "live":
        return data
    reading = store.latest_reading()
    if not reading:
        return data
    data = dict(data)
    used, total = int(reading["used"]), int(reading["total"])
    quota = dict(data.get("quota_raw") or {})
    quota["used"] = used
    quota["total"] = total
    quota["free"] = max(total - used, 0)
    quota["percent"] = round(used / total * 100, 1) if total else 0.0
    data["quota_raw"] = quota
    data["percent_raw"] = quota["percent"]
    source = {"used": used}
    summary = dict(data.get("summary") or {})
    junk_override = summary.get("junk_bytes")
    for row in summary.get("categories") or []:
        key = row.get("key")
        if key == "movies":
            source["movies_bytes"] = int(row.get("bytes") or 0)
        elif key == "tv":
            source["tv_bytes"] = int(row.get("bytes") or 0)
        elif key == "music":
            source["music_bytes"] = int(row.get("bytes") or 0)
        elif key == "downloads":
            source["downloads_bytes"] = int(row.get("bytes") or 0)
        elif key == "other":
            source["other_only_bytes"] = int(row.get("bytes") or 0)
        elif key == "junk":
            source["junk_bytes"] = int(junk_override if junk_override is not None else (row.get("bytes") or 0))
    if "junk_bytes" not in source and junk_override is not None:
        source["junk_bytes"] = int(junk_override or 0)
    split = model.categories.from_quota(source, data.get("entries") or [], used=used)
    rows = []
    for row in summary.get("categories") or []:
        item = dict(row)
        if item.get("key") in split:
            item["bytes"] = split[item["key"]]
        rows.append(item)
    summary["categories"] = rows
    if "junk" in split:
        summary["junk_bytes"] = split["junk"]
    data["summary"] = summary
    chart = data.get("chart")
    if chart:
        chart = dict(chart)
        chart["bytes"] = used
        chart["total"] = total
        chart["free"] = max(total - used, 0)
        children = []
        for child in chart.get("children") or []:
            node = dict(child)
            if node.get("key") in split:
                node["bytes"] = split[node["key"]]
            children.append(node)
        chart["children"] = children
        data["chart"] = model.balance_chart(chart)
        data["tree"] = model.chart_slice(data["chart"], 3)
    return data


def _live_storage(data):
    store = _store()
    if store is None or library.source_of(_cfg()) != "live":
        return data
    data = dict(data)
    info = store.scan_info()
    report = store.display_reclaim_report()
    if info:
        data["scan"] = {"ts": int(info["ts"]), "total": int(info["total"])}
    if report:
        report = library.clean_leftover_report(report, _cfg(), store, walk=False)
        data["report"] = report
        junk = sum(int(item.get("bytes") or 0) for item in report.get("junk") or [])
        summary = dict(data.get("summary") or {})
        summary["junk_bytes"] = junk
        data["summary"] = summary
    return data


def _key_users():
    store = _store()
    if store is None:
        return []
    names = store.setting("key_users", [])
    if not isinstance(names, list):
        return []
    return [str(name) for name in names if str(name).strip()]


def _decorate_fixes(found):
    links = model.link_settings(_cfg())
    found = dict(found or {})
    groups = []
    for group in found.get("groups") or []:
        key = group.get("key") or ""
        rows = []
        active_rows = []
        decision_rows = []
        for item in group.get("items") or []:
            row = dict(item)
            poster_id = row.get("poster_id") or ""
            if row.get("series_id") and (not poster_id or str(poster_id).startswith("plex-")):
                poster_id = "show-%s" % row["series_id"]
            elif row.get("radarr_id") and (not poster_id or str(poster_id).startswith("plex-")):
                poster_id = "movie-%s" % row["radarr_id"]
            # A Plex item that no longer points at the file cannot serve its poster.
            elif row.get("group") == "missing_plex" and str(poster_id).startswith("plex-"):
                poster_id = ""
            row["poster_id"] = poster_id
            row["poster_url"] = _poster_url(poster_id) if poster_id else ""
            row["links"] = model.entry_links({
                "kind": "show" if row.get("media") == "tv" else "movie",
                "links_src": {
                    "tmdb": row.get("tmdb_id"),
                    "tvdb": row.get("tvdb_id"),
                    "slug": row.get("slug"),
                    "rating_key": row.get("rating_key"),
                },
            }, links)
            rows.append(row)
            if row.get("needs_decision"):
                decision_rows.append(row)
            else:
                active_rows.append(row)
        group = dict(group)
        group["label"] = fixes.GROUP_LABEL.get(key, group.get("label") or key)
        group["help"] = fixes.GROUP_HELP.get(key, group.get("help") or "")
        group["items"] = rows
        group["active_items"] = active_rows
        group["decision_items"] = decision_rows
        groups.append(group)
    found["groups"] = groups
    return found


def _library_fixes(mode, data, include_ignored: bool = False):
    store = _store()
    if mode != "live":
        found = fixes.fixture_fixes()
        resolved = set(fixes._FIXTURE_RESOLVED)
        matches = dict(fixes._FIXTURE_MATCHES)
        ignored = {}
        if not include_ignored:
            ignored.update(fixes._FIXTURE_IGNORED)
            for kid in library.load_keeps(_cfg(), store) or []:
                ignored.setdefault(str(kid), {"id": str(kid)})
        return fixes.apply_user_state(found, resolved, matches, ignored)
    found = data.get("library_fixes")
    synced_at = 0
    if store is not None:
        meta = store.library_meta() or {}
        synced_at = int(meta.get("synced_at") or 0)
        if not found:
            payloads = (store.library_state() or {}).get("payloads")
            if payloads:
                payloads = library._with_disk_movies(_cfg(), store, dict(payloads))
                found = fixes.detect(payloads, _cfg().library_path_map)
    if not found:
        found = {"count": 0, "fixable": 0, "bytes": 0, "groups": []}
    resolved = set()
    matches = {}
    ignored = {}
    if store is not None:
        res_map = store.fix_resolved()
        resolved = {k for k, v in res_map.items() if int(v or 0) >= synced_at}
        matches = store.fix_matches()
        if not include_ignored:
            ignored = dict(store.fix_ignored() or {})
            for kid in library.load_keeps(_cfg(), store) or []:
                ignored.setdefault(str(kid), {"id": str(kid)})
    return fixes.apply_user_state(found, resolved, matches, ignored)


@bp.app_template_filter("swap_candidates")
def _swap_candidates(items):
    return [[item.get("id"), int(item.get("bytes") or 0),
            int(item.get("savings_bytes") or item.get("saving_bytes") or 0)] for item in items or []]


def _monitor():
    return current_app.config.get("HEADROOM_MONITOR")


def _activity_view_index(mode):
    view = None
    if mode == "live":
        cand = model._RUNTIME.get("view")
        if isinstance(cand, dict):
            view = cand
    else:
        try:
            view = model.page_data("ready")
        except Exception:
            view = None
    by_id, by_title = activity._build_view_lookup(view)
    return view, by_id, by_title


def _activity_data(mode, state: str = "ready"):
    snap = activity.snapshot(_cfg(), _store(), _monitor(), mode=mode, state=state)
    _view, by_id, by_title = _activity_view_index(mode)
    href_map = {
        "fixes": url_for("preview.fixes_page"),
        "older": url_for("preview.reclaim_look", kind="older"),
        "oversized": url_for("preview.oversized"),
        "storage": url_for("preview.storage"),
        "overview": url_for("preview.overview"),
    }
    for item in snap.get("in_progress") or []:
        if item.get("kind") == "swap" and item.get("id"):
            item["href"] = url_for("preview.activity_detail", entry_kind="swap", detail_key=item["id"])
        else:
            item["href"] = href_map.get(item.get("href_kind") or "", url_for("preview.activity_page"))
    for item in snap.get("reclaimed_recent") or []:
        ek = item.get("entry_kind") or ("swap" if item.get("kind") == "swap" else "delete")
        dk = item.get("detail_key") or item.get("id") or ""
        if dk:
            item["detail_url"] = url_for("preview.activity_detail", entry_kind=ek, detail_key=dk)
        else:
            item["detail_url"] = url_for("preview.activity_page")
        lookup = None
        if ek == "swap":
            lookup = by_id.get(str(item.get("id") or "")) or by_title.get(str(item.get("title") or "").strip().lower())
        if lookup:
            item["poster_url"] = _poster_url(lookup["poster_key"]) if lookup.get("poster_key") else ""
            item["media_kind"] = lookup.get("kind") or item.get("media_kind") or "movie"
        else:
            item.setdefault("poster_url", "")
            item.setdefault("media_kind", "show" if str(item.get("id") or "").startswith(("season-", "show-")) else "movie")
    return snap


def _base_context(active):
    mode, error = _prepare()
    state = _state()
    if mode == "live" and not error:
        state = "ready"
    if error:
        state = "error"
    cfg = _cfg()
    data = {}
    if mode == "live" and not error:
        view = model._RUNTIME.get("view")
        if isinstance(view, dict):
            data = view
    return {
        "version": __version__,
        "state": state,
        "active": active,
        "reclaim_sub": "",
        "library_fixes": _library_fixes(mode, data),
        "activity": _activity_data(mode, state),
        "source": mode,
        "fixture_mode": mode == "fixture",
        "service_error": error,
        "can_delete": cfg.delete_allowed,
        "csrf_token": csrf_token(),
        "auth_enabled": cfg.auth_enabled,
        "delete_tip": "" if cfg.delete_allowed else
        "Set a password in config.ini before anything can be deleted.",
        "sync": library.sync_status(cfg, _store()),
    }


def _context(active):
    mode, error = _prepare()
    state = _state()
    # Sample-data screens are fixture-only. Live pages keep serving the saved view.
    if mode == "live" and not error:
        state = "ready"
    if error:
        state = "error"
    if state in ("loading", "error") and error:
        data = {
            "now": model.clock(),
            "quota_raw": {"used": 0, "total": 0, "free": 0, "percent": 0.0,
                          "change_24h": None, "change_7d": None, "ts": model.clock()},
            "percent_raw": None,
            "entries": [], "oversized": [],
            "summary": model.build_summary([], [], empty=True) if mode == "fixture" else {
                "suggested_bytes": 0, "suggested_count": 0, "never_bytes": 0,
                "never_count": 0, "oversized_bytes": 0, "oversized_count": 0,
                "categories": [], "junk_bytes": 0,
            },
            "tree": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
            "report": model.build_report(empty=True) if mode == "fixture" else {
                "leftovers": {"enabled": False, "error": None, "items": [], "torrents": 0},
                "junk": [], "files": [], "duplicates": [],
            },
            "scan": {"ts": model.clock(), "total": 0},
            "look": model.build_look([]),
        }
        # Quota can still be shown when the library services are down.
        store = _store()
        reading = store.latest_reading() if store is not None else None
        if reading:
            used, total = int(reading["used"]), int(reading["total"])
            percent = used / total * 100 if total else 0.0
            data["quota_raw"] = {
                "used": used, "total": total, "free": max(total - used, 0),
                "percent": round(percent, 1), "change_24h": None, "change_7d": None,
                "ts": reading["ts"],
            }
            data["percent_raw"] = percent
    else:
        data = dict(model.page_data(state if not error else "ready"))
        data = _live_storage(data)
        data = _align_disk_totals(data)
    if "look" not in data:
        data["look"] = model.build_look(data.get("entries") or [])
    if data.get("chart"):
        data["tree"] = model.chart_slice(data["chart"], 3)
    elif data.get("entries"):
        if mode == "live" and model._RUNTIME.get("payloads") is None:
            data["tree"] = data.get("tree") or {
                "name": "Used", "bytes": 0, "total": 0, "free": 0, "children": [],
            }
        else:
            data["chart"] = model.build_tree(data["entries"])
            data["tree"] = model.chart_slice(data["chart"], 3)
    links = model.link_settings(_cfg())
    entries_src = model.apply_key_users(_copy_entries(data["entries"]), _key_users())
    entries, oversized = model.decorate(
        entries_src, list(data["oversized"]), links, _poster_url)
    _apply_keeps(entries)
    _prefix_entry_avatars(entries)
    kept_ids = _kept_id_set(entries)
    oversized = _without_kept(oversized, entries, kept_ids)
    swap_store = _store()
    swap_jobs = swap_store.replace_jobs() if swap_store is not None else {}
    look_data = json_copy(data.get("look") or model.build_look([]))
    oversized_attempted = []
    oversized_ignored = []

    def _decorate_attempted(row, job):
        c = dict(row)
        st = str(job.get("state") or "")
        is_failed = st == "failed"
        c["attempt_state"] = "failed" if is_failed else "skipped"
        c["attempt_label"] = "Failed" if is_failed else "Skipped"
        c["attempt_tone"] = "error" if is_failed else "warn"
        reason = activity._redact_urls(str(job.get("message") or ("Swap failed" if is_failed else "No good swap found")))
        c["attempt_reason"] = reason
        c["no_swap_reason"] = reason
        c["attempt_ts"] = int(job.get("finished_at") or job.get("updated") or job.get("updated_at") or job.get("at") or 0)
        c["can_add"] = bool(job.get("can_add"))
        c["detail_url"] = url_for("preview.activity_detail", entry_kind="swap", detail_key=str(row.get("id") or ""))
        return c

    if swap_jobs:
        active_oversized = []
        for row in oversized:
            if replace.stale_completed(row, swap_jobs):
                continue
            att_job = replace.attempted_swap(row, swap_jobs)
            if att_job is not None:
                oversized_attempted.append(_decorate_attempted(row, att_job))
                continue
            active_oversized.append(row)
        oversized = active_oversized
        oversized_attempted.sort(key=lambda r: (-int(r.get("attempt_ts") or 0), str(r.get("title") or "").lower()))

    def _ensure_look_id(lkey, row):
        rid = str(row.get("id") or "").strip()
        if rid:
            return rid
        raw_key = str(row.get("path") or row.get("name") or row.get("title") or "").strip().lower()
        if not raw_key:
            return ""
        import hashlib
        digest = hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:12]
        prefix = "music" if lkey == "music" else ("partial" if lkey == "incomplete" else lkey)
        rid = "%s-%s" % (prefix, digest)
        row["id"] = rid
        return rid

    for key in ("h264", "uhd", "duplicates", "incomplete", "music"):
        block = look_data.get(key)
        if not block or not isinstance(block, dict):
            continue
        before = list(block.get("items") or [])
        after = []
        attempted_rows = []
        changed = False
        is_swap_key = key in ("h264", "uhd")
        for row in before:
            _ensure_look_id(key, row)
            if _is_row_kept(row, kept_ids):
                changed = True
                continue
            if is_swap_key and swap_jobs:
                if replace.stale_completed(row, swap_jobs):
                    changed = True
                    continue
                att_job = replace.attempted_swap(row, swap_jobs)
                if att_job is not None:
                    attempted_rows.append(_decorate_attempted(row, att_job))
                    changed = True
                    continue
            after.append(row)
        if changed:
            block["items"] = after
            if key == "music":
                block["count"] = sum(int(row.get("files") or 0) for row in after)
            else:
                block["count"] = len(after)
            block["bytes"] = sum(int(row.get("bytes") or 0) for row in after)
            if "saving_bytes" in block:
                block["saving_bytes"] = sum(int(row.get("saving_bytes") or 0) for row in after)
        if is_swap_key:
            attempted_rows.sort(key=lambda r: (-int(r.get("attempt_ts") or 0), str(r.get("title") or "").lower()))
            block["attempted"] = attempted_rows
            block["attempted_count"] = len(attempted_rows)
            block["ignored"] = []
            block["ignored_count"] = 0
            block["checked"] = attempted_rows
            block["checked_count"] = len(attempted_rows)
    data["look"] = look_data
    data["summary"] = dict(data.get("summary") or {})
    data["summary"]["oversized_count"] = len(oversized)
    data["summary"]["oversized_bytes"] = sum(int(row.get("savings_bytes") or 0) for row in oversized)
    quota = dict(data["quota_raw"])
    quota["level"] = _level(data["percent_raw"])
    cfg = _cfg()
    return {
        "version": __version__,
        "state": state,
        "active": active,
        "now": data["now"],
        "quota": quota,
        "thresholds": _thresholds(),
        "entries": entries,
        "oversized": oversized,
        "oversized_attempted": oversized_attempted,
        "oversized_ignored": oversized_ignored,
        "oversized_checked": oversized_attempted,
        "summary": data["summary"],
        "tree": data["tree"],
        "look": _decorate_look(data.get("look") or model.build_look([]), links, entries),
        "library_fixes": _decorate_fixes(_library_fixes(mode, data)),
        "activity": _activity_data(mode, state),
        "reclaim_sub": "",
        "report": data["report"],
        "scan": data["scan"],
        "source": mode,
        "fixture_mode": mode == "fixture",
        "service_error": error,
        "can_delete": cfg.delete_allowed,
        "csrf_token": csrf_token(),
        "auth_enabled": _cfg().auth_enabled,
        "delete_tip": "" if cfg.delete_allowed else
        "Set a password in config.ini before anything can be deleted.",
        "sync": library.sync_status(cfg, _store()),
    }


@bp.route("/")
def overview():
    context = _context("overview")
    seasons = model.season_list(context["entries"])
    ranked = [row for row in context["entries"] if row.get("kind") == "movie" and row.get("status") == "ranked" and not row.get("kept")]
    ranked.extend(row for row in seasons if row.get("status") == "ranked" and not row.get("kept"))
    ranked.sort(key=lambda row: (-(row.get("index") or 0), row.get("title") or ""))
    context["next_entries"] = ranked
    return render_template(PAGES["overview"], **context)


@bp.route("/activity")
def activity_page():
    context = _base_context("activity")
    return render_template(PAGES["activity"], **context)


@bp.route("/api/activity")
def api_activity():
    mode = library.source_of(_cfg())
    state = _state()
    return jsonify(_activity_data(mode, state))


def _load_activity_detail(mode, entry_kind, detail_key):
    kind = str(entry_kind or "").strip().lower()
    if kind not in ("swap", "delete"):
        return None
    view, _by_id, _by_title = _activity_view_index(mode)
    detail = activity.item_detail(_cfg(), _store(), view, kind, detail_key, mode=mode)
    if detail is None:
        return None
    detail["poster_url"] = _poster_url(detail["poster_key"]) if detail.get("poster_key") else ""
    detail["links"] = model.entry_links(
        {"kind": detail.get("media_kind") or "movie", "links_src": detail.get("links_src") or {}},
        model.link_settings(_cfg()),
    )
    return detail


@bp.route("/activity/<entry_kind>/<path:detail_key>")
def activity_detail(entry_kind, detail_key):
    if str(entry_kind or "").strip().lower() not in ("swap", "delete"):
        abort(404)
    context = _base_context("activity")
    detail = _load_activity_detail(context["source"], entry_kind, detail_key)
    if detail is None:
        abort(404)
    context["detail"] = detail
    context["back_url"] = url_for("preview.activity_page")
    return render_template("preview/activity_detail.html", **context)


@bp.route("/api/activity/item/<entry_kind>/<path:detail_key>")
def api_activity_detail(entry_kind, detail_key):
    if str(entry_kind or "").strip().lower() not in ("swap", "delete"):
        abort(404)
    mode, _err = _prepare()
    detail = _load_activity_detail(mode, entry_kind, detail_key)
    if detail is None:
        abort(404)
    return jsonify(detail)


def _reclaim_page(sub="ranked"):
    context = _context("reclaim")
    context["reclaim_sub"] = sub
    season_entries = model.season_list(context["entries"])
    ranked = [row for row in context["entries"] if row.get("kind") == "movie" and row.get("status") == "ranked"]
    ranked.extend(row for row in season_entries if row.get("status") == "ranked")
    ranked.sort(key=lambda row: (-(row.get("index") or 0), row.get("title") or ""))
    # Show rows stay off the ranked list. A show is kept or left unranked as a whole.
    folds = [row for row in context["entries"]
             if row.get("kind") == "show" and (row.get("kept") or row.get("status") != "ranked")]
    unranked_seasons = [row for row in season_entries if row.get("status") != "ranked"]
    context["entry_total"] = len(ranked) + len(folds) + len(unranked_seasons)
    if context["state"] == "ready":
        context["entries"] = ranked[:20]
    else:
        context["entries"] = ranked
    context["fold_entries"] = folds
    context["season_entries"] = unranked_seasons
    context["page_entries"] = [model.slim_reclaim_entry(row) if row.get("kind") != "season" else row
                               for row in context["entries"]]
    context["page_entries"].extend(
        model.slim_reclaim_entry(row) if row.get("kind") != "season" else row for row in folds)
    context["page_entries"].extend(context["season_entries"])
    if sub == "never" or request.args.get("view") == "never":
        context["start_never"] = True
        context["reclaim_sub"] = "never"
    return render_template(PAGES["reclaim"], **context)


@bp.route("/reclaim")
def reclaim():
    if request.args.get("view") == "never":
        return redirect(url_for("preview.reclaim_never"), code=302)
    return _reclaim_page("ranked")


@bp.route("/reclaim/seasons")
def reclaim_seasons():
    return redirect(url_for("preview.reclaim", type="show"), code=302)


@bp.route("/reclaim/never")
def reclaim_never():
    return _reclaim_page("never")


@bp.route("/reclaim/fixes")
def reclaim_fixes():
    return redirect(url_for("preview.fixes_page"), code=302)


@bp.route("/fixes")
def fixes_page():
    context = _context("fixes")
    context["fix_job"] = fixes.job_status()
    groups = context["library_fixes"].get("groups") or []
    tab = next((group["key"] for group in groups if group.get("count")), "")
    context["fix_tab"] = tab
    return render_template("preview/fixes.html", **context)


@bp.route("/more")
def more():
    return redirect(url_for("preview.settings"), code=302)


@bp.route("/api/reclaim/entries")
def api_reclaim_entries():
    context = _context("reclaim")
    rows = [model.slim_reclaim_entry(row) for row in context["entries"]]
    rows.extend(model.season_list(context["entries"]))
    return jsonify({"entries": rows})


@bp.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST" and not _check_csrf():
        abort(400)
    context = _base_context("settings")
    users = library.settings_users(_cfg(), _store())
    chosen = set(_key_users())
    store = _store()
    if request.method == "POST":
        if request.form.get("notify_prefs"):
            if store is not None:
                alerts.save_prefs(_cfg(), store, {
                    "getting_full": request.form.get("getting_full") == "on",
                    "nearly_full": request.form.get("nearly_full") == "on",
                    "sync": request.form.get("sync") == "on",
                    "stuck": request.form.get("stuck") == "on",
                    "swap_complete": request.form.get("swap_complete") == "on",
                    "swap_failed": request.form.get("swap_failed") == "on",
                    "swap_skipped": request.form.get("swap_skipped") == "on",
                    "getting_full_percent": request.form.get("getting_full_percent"),
                    "nearly_full_percent": request.form.get("nearly_full_percent"),
                })
            context["notify_saved"] = True
        else:
            picked = [name for name in request.form.getlist("key_user") if name in users]
            if store is not None:
                store.save_setting("key_users", picked)
            chosen = set(picked)
            context["saved"] = True
    context["users"] = users
    context["key_users"] = chosen
    context["active"] = "settings"
    context["notify"] = alerts.prefs_for(_cfg(), store) if store is not None else alerts.prefs_for(_cfg(), _EmptyStore())
    context["notify_devices"] = push.public_devices(store) if store is not None else []
    current_device = getattr(g, "device", None)
    current_device_id = current_device["id"] if current_device else None
    context["auth_passkeys"] = auth_mod.public_passkeys(store) if store is not None else []
    context["auth_devices"] = auth_mod.public_devices(store, current_device_id) if store is not None else []
    context["current_device_id"] = current_device_id
    context["default_passkey_name"] = auth_mod.passkey_default_name(request.headers.get("User-Agent") or "")
    return render_template("preview/settings.html", **context)


class _EmptyStore:
    def setting(self, key, default=None):
        return default


@bp.route("/api/push")
def api_push():
    store = _store()
    cfg = _cfg()
    endpoint = (request.args.get("endpoint") or "").strip()
    return jsonify({
        "public_key": push.public_key(cfg.data_dir),
        "prefs": alerts.prefs_for(cfg, store) if store is not None else {},
        "devices": push.public_devices(store, endpoint) if store is not None else [],
    })


@bp.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    if not _check_csrf():
        return jsonify({"ok": False, "error": "missing CSRF token"}), 400
    store = _store()
    if store is None:
        return jsonify({"ok": False, "error": "Store is unavailable."}), 400
    body = _json_dict()
    endpoint = str(body.get("endpoint") or "").strip()
    keys = body.get("keys")
    if not isinstance(keys, dict):
        return jsonify({"ok": False, "error": "That notification subscription is incomplete."}), 400
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint.startswith("https://") or not p256dh or not auth:
        return jsonify({"ok": False, "error": "That notification subscription is incomplete."}), 400
    bad_endpoint = push.validate_endpoint(endpoint)
    if bad_endpoint:
        return jsonify({"ok": False, "error": bad_endpoint}), 400
    label = str(body.get("label") or "").strip() or push.device_label(request.headers.get("User-Agent") or "")
    store.save_push_subscription(endpoint, p256dh, auth, label[:40])
    return jsonify({"ok": True, "devices": push.public_devices(store, endpoint)})


@bp.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    if not _check_csrf():
        return jsonify({"ok": False, "error": "missing CSRF token"}), 400
    store = _store()
    if store is None:
        return jsonify({"ok": False, "error": "Store is unavailable."}), 400
    body = _json_dict()
    endpoint = str(body.get("endpoint") or "").strip()
    if body.get("id") is not None:
        try:
            sub_id = int(body.get("id"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid device id."}), 400
        store.delete_push_subscription_id(sub_id)
    elif endpoint:
        store.delete_push_subscription(endpoint)
    else:
        return jsonify({"ok": False, "error": "Choose a device to remove."}), 400
    return jsonify({"ok": True, "devices": push.public_devices(store, endpoint)})


@bp.route("/api/push/test", methods=["POST"])
def api_push_test():
    if not _check_csrf():
        return jsonify({"ok": False, "error": "missing CSRF token"}), 400
    store = _store()
    cfg = _cfg()
    if store is None:
        return jsonify({"ok": False, "error": "Store is unavailable."}), 400
    if not store.list_push_subscriptions():
        return jsonify({"ok": False, "error": "Turn on notifications for this device first."}), 400
    root = (cfg.base_url or "").rstrip("/")
    payload = {
        "title": "Headroom notifications are on",
        "body": "This device will get free-space, sync, and stuck-download alerts.",
        "url": (root + "/") if root else "/",
        "icon": (root + "/static/preview/icons/icon-192.png") if root else "/static/preview/icons/icon-192.png",
        "kind": "test",
    }
    sent = push.deliver(cfg, store, payload)
    if not sent:
        return jsonify({"ok": False, "error": "The test notification could not be sent."}), 502
    return jsonify({"ok": True, "sent": sent})


@bp.route("/api/push/prefs", methods=["POST"])
def api_push_prefs():
    if not _check_csrf():
        return jsonify({"ok": False, "error": "missing CSRF token"}), 400
    store = _store()
    if store is None:
        return jsonify({"ok": False, "error": "Store is unavailable."}), 400
    raw = request.get_json(silent=True)
    if raw is not None and not isinstance(raw, dict):
        return jsonify({"ok": False, "error": "Expected a JSON object."}), 400
    prefs = alerts.save_prefs(_cfg(), store, raw or {})
    return jsonify({"ok": True, "prefs": prefs})


@bp.route("/oversized")
@bp.route("/reclaim/oversized")
def oversized():
    context = _context("reclaim")
    context["reclaim_sub"] = "oversized"
    return render_template(PAGES["oversized"], **context)


@bp.route("/reclaim/large")
def reclaim_large():
    return redirect(url_for("preview.oversized"), code=302)


@bp.route("/storage")
def storage():
    return render_template(PAGES["storage"], **_context("storage"))


LOOK_VIEWS = {
    "incomplete": "Incomplete downloads",
    "h264": "Older format",
    "music": "Music",
    "duplicates": "Duplicates",
}


LOOK_SUB = {
    "incomplete": "incomplete",
    "h264": "older",
    "music": "music",
    "duplicates": "duplicates",
}


@bp.route("/look/<kind>")
def look(kind):
    mapped = LOOK_SUB.get(kind)
    if not mapped:
        abort(404)
    return redirect(url_for("preview.reclaim_look", kind=mapped), code=302)


@bp.route("/reclaim/<kind>")
def reclaim_look(kind):
    mapped = {value: key for key, value in LOOK_SUB.items()}
    look_kind = kind if kind in LOOK_VIEWS else mapped.get(kind)
    if look_kind not in LOOK_VIEWS:
        abort(404)
    context = _context("reclaim")
    context["look_kind"] = look_kind
    context["look_title"] = LOOK_VIEWS[look_kind]
    context["reclaim_sub"] = LOOK_SUB[look_kind]
    return render_template("preview/look.html", **context)


@bp.route("/api/look/incomplete/plan", methods=["POST"])
def api_incomplete_plan():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    ids = _json_dict().get("ids")
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
        return jsonify({"error": "Invalid selection."}), 400
    try:
        planned = removal.plan_partials(_cfg(), ids, _store())
    except removal.RemovalError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify(planned)


@bp.route("/api/look/incomplete", methods=["POST"])
def api_incomplete_delete():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    ids = _json_dict().get("ids")
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
        return jsonify({"error": "Invalid selection."}), 400
    try:
        result = removal.delete_partials(_cfg(), ids, _store())
    except removal.RemovalError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify(result)


@bp.route("/api/library/directories")
def api_directories():
    _prepare()
    path = request.args.get("path", "")
    if library.source_of(_cfg()) == "live":
        return jsonify(_live_directories(path))
    return jsonify(model.directories_payload(path))


def _live_directories(path):
    cfg = _cfg()
    store = _store()
    info = store.scan_info() if store is not None else None
    listing = store.dir_listing(path.strip("/"), cfg.top_n) if info else None
    if info and listing is None and path:
        listing = store.dir_listing("", cfg.top_n)
    if info:
        info = dict(info)
        info["listing"] = listing
    monitor = current_app.config.get("HEADROOM_MONITOR")
    return {
        "scan": info,
        "enabled": cfg.scan_enabled,
        "scanning": bool(monitor and monitor.scanning),
        "error": monitor.scan_error if monitor else None,
        "interval": cfg.scan_interval,
    }


def _history_entry(item_id):
    view = model._RUNTIME.get("view")
    if view and view.get("entries") is not None and model._RUNTIME.get("payloads") is None:
        entries = view.get("entries") or []
    else:
        entries = model.build_library()["entries"]
    entry = next((row for row in entries if row["id"] == item_id), None)
    show = entry.get("kind") == "show" if entry else False
    if entry is None and item_id.startswith("season-"):
        for row in entries:
            if any(season.get("id") == item_id for season in row.get("seasons") or []):
                entry = row
                show = True
                break
    if entry is None and view:
        for row in view.get("oversized") or []:
            if row.get("id") == item_id:
                entry = row
                show = str(item_id).startswith("season-") or row.get("kind") != "movie"
                break
    return entry, show


def _current_username():
    auth = request.authorization
    return getattr(g, "auth_user", None) or (auth.username if auth is not None and auth.username else None)


def _clear_kept_extras(ids):
    store = _store()
    live = library.source_of(_cfg()) == "live"
    for item_id in ids:
        if store is not None:
            store.set_keep_meta(item_id, None)
            store.set_swap_ignored(item_id, None)
            store.set_fix_ignored(item_id, None)
        if not live:
            fixes._FIXTURE_IGNORED.pop(item_id, None)


@bp.route("/reclaim/kept")
def reclaim_kept():
    context = _context("reclaim")
    context["reclaim_sub"] = "kept"
    context["kept_items"] = _kept_items(context["entries"], mode=context["source"])
    return render_template("preview/kept.html", **context)


_KEPT_KIND_LABEL = {
    "movie": "Movie",
    "show": "TV Show",
    "season": "Season",
    "duplicate": "Duplicate",
    "incomplete": "Incomplete",
    "music": "Music",
    "fix": "Library fix",
}


def _kept_items(entries, mode=None):
    store = _store()
    cfg = _cfg()
    if mode is None:
        mode = library.source_of(cfg)
    records = {str(row["id"]): dict(row) for row in library.load_keep_records(cfg, store) if row.get("id")}
    keep_meta = store.keep_meta() if store is not None else {}
    swap_ignored = store.swap_ignored() if store is not None else {}
    fix_ignored = (store.fix_ignored() if store is not None else {}) if mode == "live" else dict(fixes._FIXTURE_IGNORED)
    if mode == "live" and store is not None:
        # Also include any legacy swap_ignored or fix_ignored rows not yet in keeps table
        for item_id, rec in (swap_ignored or {}).items():
            sid = str(item_id)
            if sid and sid not in records:
                records[sid] = {"id": sid, "kept_at": (rec or {}).get("ts") or 0, "kept_by": ""}
    else:
        for item_id, rec in (swap_ignored or {}).items():
            sid = str(item_id)
            if sid and sid not in records:
                records[sid] = {"id": sid, "kept_at": (rec or {}).get("ts") or 0, "kept_by": ""}
    for item_id, rec in (fix_ignored or {}).items():
        sid = str(item_id)
        if sid and sid not in records:
            records[sid] = {"id": sid, "kept_at": (rec or {}).get("ignored_at") or 0, "kept_by": ""}

    # Build raw look & fixes lookup so non-entry items get rich titles/sizes/posters
    raw_look_by_id = {}
    raw_fixes_by_id = {}
    try:
        raw_data = model.page_data("ready")
        raw_look = raw_data.get("look") or {}
        kind_for_look = {
            "duplicates": "duplicate",
            "incomplete": "incomplete",
            "music": "music",
            "h264": "movie",
            "uhd": "movie",
        }
        for lkey, dkind in kind_for_look.items():
            for row in (raw_look.get(lkey) or {}).get("items") or []:
                rid = str(row.get("id") or "").strip()
                if not rid:
                    raw_key = str(row.get("path") or row.get("name") or row.get("title") or "").strip().lower()
                    if raw_key:
                        import hashlib
                        digest = hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:12]
                        prefix = "music" if lkey == "music" else ("partial" if lkey == "incomplete" else lkey)
                        rid = "%s-%s" % (prefix, digest)
                if rid and rid not in raw_look_by_id:
                    item_copy = dict(row)
                    item_copy["id"] = rid
                    item_copy.setdefault("_look_kind", dkind)
                    raw_look_by_id[rid] = item_copy
        all_fixes = _decorate_fixes(_library_fixes(mode, raw_data, include_ignored=True))
        for grp in all_fixes.get("groups") or []:
            g_label = grp.get("label") or ""
            for row in grp.get("items") or []:
                rid = str(row.get("id") or "")
                if rid:
                    fc = dict(row)
                    fc.setdefault("group_label", g_label)
                    raw_fixes_by_id[rid] = fc
    except Exception:
        pass

    found = []
    seen = set()

    def add(item, kind, kind_label=None):
        item_id = str(item.get("id") or "")
        if not item_id or item_id in seen or item_id not in records:
            return
        record = records[item_id]
        seen.add(item_id)
        kept_at = record.get("kept_at")
        found.append({
            "id": item_id,
            "kind": kind,
            "kind_label": kind_label or _KEPT_KIND_LABEL.get(kind, ""),
            "title": item.get("title") or item.get("name") or item_id,
            "subtitle": item.get("subtitle") or "",
            "bytes": int(item.get("bytes") or 0),
            "poster_url": item.get("poster_url"),
            "kept_at": kept_at,
            "kept_when": "Kept earlier" if not kept_at else model.format_day(int(kept_at)),
            "kept_by": record.get("kept_by") or "",
        })

    for entry in entries:
        if entry.get("kind") == "movie":
            add(entry, "movie")
        elif entry.get("kind") == "show":
            add(entry, "show")
            for season in entry.get("seasons") or []:
                season_row = dict(season)
                season_row["title"] = entry.get("title")
                season_row["subtitle"] = season.get("label") or season.get("subtitle") or ""
                season_row["poster_url"] = entry.get("poster_url")
                add(season_row, "season")

    for item_id, record in records.items():
        if item_id in seen:
            continue
        meta = dict(keep_meta.get(item_id) or {})
        fix_row = raw_fixes_by_id.get(item_id) or {}
        fix_ig = fix_ignored.get(item_id) or {}
        swap_ig = swap_ignored.get(item_id) or {}
        look_row = raw_look_by_id.get(item_id) or {}

        if fix_row or fix_ig or meta.get("kind") == "fix" or item_id.startswith("fix-"):
            g_label = meta.get("group_label") or fix_row.get("group_label") or fix_ig.get("group_label") or "Library fix"
            title = meta.get("title") or fix_row.get("title") or fix_ig.get("title") or item_id
            subtitle = meta.get("subtitle") or g_label
            add({
                "id": item_id,
                "title": title,
                "subtitle": subtitle,
                "bytes": int(meta.get("bytes") or fix_row.get("bytes") or fix_ig.get("bytes") or 0),
                "poster_url": meta.get("poster_url") or fix_row.get("poster_url"),
            }, "fix", kind_label=g_label)
            continue

        if look_row:
            lkind = meta.get("kind") or look_row.get("_look_kind") or "movie"
            if lkind == "movie" and str(item_id).startswith("season-"):
                lkind = "season"
            elif lkind == "movie" and str(item_id).startswith("show-"):
                lkind = "show"
            add({
                "id": item_id,
                "title": meta.get("title") or look_row.get("title") or look_row.get("name") or item_id,
                "subtitle": meta.get("subtitle") or look_row.get("subtitle") or (look_row.get("path") if lkind in ("duplicate", "incomplete") else "") or "",
                "bytes": int(meta.get("bytes") or look_row.get("bytes") or 0),
                "poster_url": meta.get("poster_url") or look_row.get("poster_url"),
            }, lkind)
            continue

        fallback_kind = (
            meta.get("kind")
            or swap_ig.get("kind")
            or ("season" if item_id.startswith("season-")
                else "show" if item_id.startswith("show-")
                else "duplicate" if item_id.startswith(("copy-", "tvcopy-"))
                else "incomplete" if item_id.startswith(("partial-", "inc-"))
                else "music" if item_id.startswith("music-")
                else "movie")
        )
        add({
            "id": item_id,
            "title": meta.get("title") or swap_ig.get("title") or item_id,
            "subtitle": meta.get("subtitle") or swap_ig.get("subtitle") or meta.get("path") or "",
            "bytes": int(meta.get("bytes") or swap_ig.get("bytes") or 0),
            "poster_url": meta.get("poster_url") or None,
        }, fallback_kind)

    found.sort(key=lambda row: (-(row.get("kept_at") or 0), str(row.get("title") or "").lower()))
    return found


@bp.route("/api/unkeep", methods=["POST"])
def api_unkeep():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    raw_ids = body.get("ids")
    if raw_ids is None:
        ids = []
    elif isinstance(raw_ids, list):
        ids = list(raw_ids)
    else:
        return jsonify({"error": "ids must be a list"}), 400
    if body.get("id"):
        ids.append(body.get("id"))
    ids = [str(item) for item in ids if isinstance(item, (str, int)) and str(item)]
    if not ids:
        return jsonify({"error": "id is required"}), 400
    kept = library.unkeep_many(_cfg(), ids, _store())
    _clear_kept_extras(ids)
    return jsonify({"ok": True, "kept": kept})


@bp.route("/api/replace/search")
def api_replace_search():
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    item_id = str(request.args.get("id") or "")
    efficient = request.args.get("efficient") == "1"
    swap = request.args.get("swap") == "1"
    manual = request.args.get("manual") == "1"
    try:
        return jsonify(replace.search(_cfg(), item_id, efficient=efficient, swap=swap, manual=manual))
    except replace.ReplaceError as exc:
        return jsonify({"error": str(exc)}), exc.status


@bp.route("/api/replace/grab", methods=["POST"])
def api_replace_grab():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    body = _json_dict()
    try:
        episodes = body.get("episodes") if isinstance(body.get("episodes"), list) else None
        release = body.get("release") if isinstance(body.get("release"), dict) else None
        return jsonify(replace.grab(
            _cfg(), _store(), str(body.get("id") or ""),
            str(body.get("guid") or ""), int(body.get("indexer_id") or 0),
            episodes=episodes, release=release))
    except replace.ReplaceError as exc:
        return jsonify({"error": str(exc)}), exc.status
    except (TypeError, ValueError):
        return jsonify({"error": "Pick a release."}), 400


@bp.route("/api/replace/ignore", methods=["POST"])
def api_replace_ignore():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    store = _store()
    body = _json_dict()
    ignore = body.get("ignore", True) is not False
    ids = body.get("ids") if isinstance(body.get("ids"), list) else []
    if body.get("id"):
        ids = list(ids) + [body.get("id")]
    clean_ids = list(dict.fromkeys(str(i).strip() for i in ids if isinstance(i, (str, int)) and str(i).strip()))
    if not clean_ids:
        return jsonify({"error": "id is required"}), 400
    username = _current_username()
    kept_list = []
    for item_id in clean_ids:
        kept_list = library.set_keep(_cfg(), item_id, ignore, username, store)
        if store is not None:
            if ignore:
                meta = {
                    "title": str(body.get("title") or item_id),
                    "subtitle": str(body.get("subtitle") or ""),
                    "kind": str(body.get("kind") or ("season" if item_id.startswith("season-") else ("show" if item_id.startswith("show-") else "movie"))),
                    "bytes": int(body.get("bytes") or 0),
                }
                store.set_keep_meta(item_id, meta)
            else:
                store.set_keep_meta(item_id, None)
            store.set_swap_ignored(item_id, None)
    return jsonify({"ok": True, "kept": kept_list, "ignored": {k: True for k in kept_list}})


@bp.route("/api/activity/cancel", methods=["POST"])
def api_activity_cancel():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    kind = str(body.get("kind") or "").strip().lower()
    item_id = str(body.get("id") or "").strip()
    if kind in ("swap", "fix"):
        denied = _require_delete()
        if denied:
            return denied
    msg = ""
    if kind == "swap":
        _mode, _err = _prepare()
        try:
            res = replace.cancel_swap(_cfg(), _store(), item_id)
            msg = str(res.get("message") or "Swap cancelled.")
        except replace.ReplaceError as exc:
            return jsonify({"error": str(exc)}), exc.status
    elif kind == "fix":
        res = fixes.cancel_job()
        if not res.get("ok"):
            return jsonify({"error": str(res.get("error") or "No fix job is running.")}), 409
        msg = str(res.get("message") or "Stopping library fixes…")
    elif kind == "scan":
        mon = _monitor()
        if mon is None or not mon.cancel_scan():
            return jsonify({"error": "No directory scan is running."}), 409
        msg = "Directory scan cancelled."
    else:
        return jsonify({"error": "This task cannot be cancelled."}), 400
    mode = library.source_of(_cfg())
    return jsonify({"ok": True, "message": msg, "activity": _activity_data(mode, "ready")})


@bp.route("/api/replace/add", methods=["POST"])
def api_replace_add():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    body = _json_dict()
    try:
        return jsonify(replace.add_to_radarr(_cfg(), str(body.get("id") or "")))
    except replace.ReplaceError as exc:
        return jsonify({"error": str(exc)}), exc.status


@bp.route("/api/replace/start", methods=["POST"])
def api_replace_start():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    body = _json_dict()
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        return jsonify({"error": "Pick at least one title."}), 400
    if body.get("id"):
        ids = list(ids) + [body.get("id")]
    ids = list(dict.fromkeys(str(i) for i in ids if isinstance(i, (str, int)) and str(i)))
    if not ids:
        return jsonify({"error": "Pick at least one title."}), 400
    if len(ids) > 200:
        return jsonify({"error": "Pick no more than 200 titles at a time."}), 400
    try:
        return jsonify(replace.start_background(
            _cfg(), _store(), ids, swap=bool(body.get("swap")),
            efficient=bool(body.get("efficient"))))
    except replace.ReplaceError as exc:
        return jsonify({"error": str(exc)}), exc.status


@bp.route("/api/replace/status")
def api_replace_status():
    if _store() is not None and not _store().replace_jobs():
        return jsonify({"jobs": {}})
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error, "jobs": replace.public_status(replace.status(_cfg(), _store())).get("jobs") or {}}), 502
    return jsonify(replace.public_status(replace.status(_cfg(), _store())))


@bp.route("/api/library/item-detail")
def api_item_detail():
    item_id = str(request.args.get("id") or "")
    if not item_id:
        abort(404)
    _mode, error = _prepare()
    if error:
        abort(502)
    data = model.page_data("ready")
    links = model.link_settings(_cfg())
    entries_src = model.apply_key_users(_copy_entries(data.get("entries") or []), _key_users())
    entries, _oversized = model.decorate(entries_src, [], links, _poster_url)
    _apply_keeps(entries)
    _prefix_entry_avatars(entries)
    entry = next((row for row in entries if row["id"] == item_id), None)
    season = None
    if entry is None and item_id.startswith("season-"):
        for row in entries:
            season = next((item for item in row.get("seasons") or [] if item.get("id") == item_id), None)
            if season is not None:
                entry = row
                break
    if entry is None:
        abort(404)
    return render_template("preview/_detail.html", e=entry, season=season)


@bp.route("/api/library/item-history")
def api_item_history():
    item_id = str(request.args.get("id") or "")
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    prefix = (request.script_root or "").rstrip("/")
    if library.source_of(_cfg()) != "live":
        entry, show = _history_entry(item_id)
        if entry is None:
            return jsonify({"error": "Unknown title."}), 404
        if item_id.startswith("season-"):
            library_view = model.build_library()
            for row in library_view.get("oversized_src") or []:
                if row.get("id") == item_id:
                    return jsonify({"watchers": _prefix_avatars(row.get("watchers") or [], prefix)})
        return jsonify({"watchers": _prefix_avatars(entry.get("watchers") or [], prefix)})
    entry, show = _history_entry(item_id)
    if entry is None:
        return jsonify({"error": "Unknown title."}), 404
    store = _store()
    cached = store.item_watch(item_id) if store is not None else None
    if cached is not None:
        return jsonify({"watchers": _prefix_avatars(cached, prefix)})
    # The saved summary is enough for the row. Do not scan history on the request.
    return jsonify({"watchers": _prefix_avatars(entry.get("watchers") or [], prefix)})


@bp.route("/api/chart")
def api_chart():
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    node_id = (request.args.get("id") or "").strip()
    payload = model.chart_payload(node_id)
    if node_id and not payload:
        return jsonify({"error": "Unknown chart segment."}), 404
    return jsonify(payload)


@bp.route("/api/library/history")
def api_history():
    rng = request.args.get("range", "90d")
    if library.source_of(_cfg()) == "fixture":
        _mode, error = _prepare()
        if error:
            return jsonify({"error": error}), 502
        return jsonify(model.history_payload(rng))
    store = _store()
    if store is None:
        return jsonify({"error": "No snapshot store is configured."}), 502
    return jsonify(snapshots.chart_payload(_cfg(), store, rng))


@bp.route("/api/plan")
def api_plan():
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    target, exclude, keep_ids, err = model.parse_plan_args(
        request.args.get("target_gb"), request.args.get("exclude"),
        request.args.get("keep"), "keep" in request.args)
    if err:
        return jsonify({"error": err}), 400
    entries = _copy_entries(model.library_entries())
    model.apply_key_users(entries, _key_users())
    _apply_keeps(entries)
    return jsonify(model.plan(target, exclude, entries=entries, keep_ids=keep_ids))


@bp.route("/api/library/refresh", methods=["POST"])
def api_refresh():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    if library.source_of(_cfg()) != "live":
        return jsonify({"error": "Sample data does not refresh from services."}), 409
    try:
        return jsonify(library.request_refresh(_cfg(), _store())), 202
    except library.LibraryError as exc:
        status = 429 if "once a minute" in str(exc) else 409
        return jsonify({"error": str(exc)}), status


@bp.route("/api/keep", methods=["POST"])
def api_keep():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    item_id = str(body.get("id") or "").strip()
    if not item_id:
        return jsonify({"error": "id is required"}), 400
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    entries = _copy_entries(model.library_entries())
    _apply_keeps(entries)
    username = _current_username()
    store = _store()
    keep_flag = bool(body.get("kept"))
    kept = library.set_keep(_cfg(), item_id, keep_flag, username, store)
    if keep_flag:
        raw_meta = body.get("meta") if isinstance(body.get("meta"), dict) else body
        has_meta = any(raw_meta.get(k) for k in ("title", "subtitle", "kind", "bytes", "path", "group_label"))
        if store is not None and has_meta:
            meta = {
                "title": str(raw_meta.get("title") or item_id),
                "subtitle": str(raw_meta.get("subtitle") or ""),
                "kind": str(raw_meta.get("kind") or ""),
                "bytes": int(raw_meta.get("bytes") or 0),
                "path": str(raw_meta.get("path") or ""),
                "group_label": str(raw_meta.get("group_label") or ""),
            }
            store.set_keep_meta(item_id, meta)
    else:
        _clear_kept_extras([item_id])
    return jsonify({"ok": True, "kept": kept})


@bp.route("/api/season-current", methods=["POST"])
def api_season_current():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    show_id = str(body.get("id") or "")
    try:
        season = int(body.get("season"))
    except (TypeError, ValueError):
        return jsonify({"error": "season is required"}), 400
    if not show_id.startswith("show-") or season <= 0:
        return jsonify({"error": "Pick a show and a season."}), 400
    library.save_season_override(_cfg(), show_id, season, _store())
    return jsonify({"ok": True, "id": show_id, "season": season})


def _fix_items(ids, group=""):
    mode, error = _prepare()
    if error and mode == "live":
        raise RuntimeError(error)
    data = model.page_data()
    found_fixes = _library_fixes(mode, data)
    wanted = set(ids or [])
    found = []
    seen = set()
    for block in found_fixes.get("groups") or []:
        if group and block.get("key") != group:
            continue
        for item in block.get("items") or []:
            item_id = item.get("id")
            if item_id not in wanted or item_id in seen:
                continue
            seen.add(item_id)
            found.append(item)
    return found


@bp.route("/api/fixes/plan", methods=["POST"])
def api_fixes_plan():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return jsonify({"error": "Select at least one item."}), 400
    try:
        items = _fix_items(ids, str(body.get("group") or ""))
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    if not items:
        return jsonify({"error": "Select at least one item."}), 400
    return jsonify(fixes.confirm_summary(items))


@bp.route("/api/fixes/run", methods=["POST"])
def api_fixes_run():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    cfg = _cfg()
    mode = library.source_of(cfg)
    if mode == "live" and not cfg.delete_allowed:
        return jsonify({"error": "Deletion is disabled until a password is set."}), 403
    body = _json_dict()
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return jsonify({"error": "Select at least one item."}), 400
    try:
        items = _fix_items(ids, str(body.get("group") or ""))
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    if not items:
        return jsonify({"error": "Select at least one item."}), 400
    blocked = [it for it in items if not it.get("selectable") or it.get("ambiguous") or it.get("needs_decision")]
    if blocked:
        return jsonify({"error": "Some selected items still need a decision before fixing."}), 400
    try:
        job = fixes.start_job(cfg, _store(), items, fixture=(mode != "live"))
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify(job)


@bp.route("/api/fixes/status")
def api_fixes_status():
    store = _store()
    mode, error = _prepare()
    if error and mode == "live":
        return jsonify({
            "error": error,
            "job": fixes.job_status(),
            "log": store.fix_log() if store is not None else [],
            "fixable": 0,
            "count": 0,
        }), 502
    found = _library_fixes(mode, model.page_data()) if mode else {"fixable": 0, "count": 0}
    return jsonify({
        "job": fixes.job_status(),
        "log": store.fix_log() if store is not None else [],
        "fixable": int(found.get("fixable") or 0),
        "count": int(found.get("count") or 0),
    })


@bp.route("/api/fixes/candidates")
def api_fixes_candidates():
    item_id = str(request.args.get("id") or "").strip()
    query = str(request.args.get("q") or "").strip()
    if not item_id:
        return jsonify({"error": "id is required"}), 400
    mode, error = _prepare()
    if error and mode == "live":
        return jsonify({"error": error}), 502
    try:
        items = _fix_items([item_id])
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    if not items:
        return jsonify({"error": "Unknown fix item."}), 404
    item = items[0]
    try:
        res = fixes.lookup_candidates(_cfg(), item, query=query, fixture=(mode != "live"))
    except (ServiceError, ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 502
    res["auto_applied"] = False
    res["id"] = item_id
    return jsonify(res)


@bp.route("/api/fixes/match", methods=["POST"])
def api_fixes_match():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    item_id = str(body.get("id") or "").strip()
    tmdb_id = str(body.get("tmdb_id") or "").strip()
    tvdb_id = str(body.get("tvdb_id") or "").strip()
    if not item_id or (not tmdb_id and not tvdb_id):
        return jsonify({"error": "id and tmdb_id or tvdb_id are required"}), 400
    try:
        year = int(body.get("year") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "year must be a number"}), 400
    mode, error = _prepare()
    if error and mode == "live":
        return jsonify({"error": error}), 502
    match_data = {
        "tmdb_id": tmdb_id,
        "tvdb_id": tvdb_id,
        "title": str(body.get("title") or ""),
        "year": year,
    }
    if mode != "live":
        fixes._FIXTURE_MATCHES[item_id] = match_data
    elif _store() is not None:
        _store().set_fix_match(item_id, match_data)
    found = _library_fixes(mode, model.page_data())
    return jsonify({"ok": True, "id": item_id, "match": match_data, "fixable": int(found.get("fixable") or 0)})


@bp.route("/api/fixes/ignore", methods=["POST"])
def api_fixes_ignore():
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    body = _json_dict()
    raw_ids = body.get("ids")
    ids: List[str] = []
    if isinstance(raw_ids, list):
        for entry in raw_ids:
            text = str(entry or "").strip()
            if text and text not in ids:
                ids.append(text)
    single_id = str(body.get("id") or "").strip()
    if single_id and single_id not in ids:
        ids.append(single_id)
    ignored = bool(body.get("ignored", True))
    if not ids:
        return jsonify({"error": "id is required"}), 400
    mode, error = _prepare()
    if error and mode == "live":
        return jsonify({"error": error}), 502
    data = model.page_data()
    store = _store()
    username = _current_username()
    items_out: List[Dict[str, Any]] = []
    if ignored:
        all_found = _library_fixes(mode, data, include_ignored=True)
        by_id: Dict[str, Dict[str, Any]] = {}
        for grp in all_found.get("groups") or []:
            g_key = grp.get("key") or ""
            g_label = grp.get("label") or fixes.GROUP_LABEL.get(g_key, g_key)
            for it in grp.get("items") or []:
                iid = str(it.get("id") or "")
                if iid:
                    row = dict(it)
                    row.setdefault("group", g_key)
                    row.setdefault("group_label", g_label)
                    by_id[iid] = row
        now_ts = int(model.clock())
        for item_id in ids:
            target = by_id.get(item_id) or {}
            g_key = str(target.get("group") or "")
            g_label = target.get("group_label") or fixes.GROUP_LABEL.get(g_key, g_key)
            meta = {
                "id": item_id,
                "title": target.get("title") or (str(body.get("title") or item_id) if len(ids) == 1 else item_id),
                "year": target.get("year") or 0,
                "path": target.get("path") or "",
                "bytes": int(target.get("bytes") or 0),
                "group": g_key,
                "group_label": g_label,
                "media": target.get("media") or "movie",
                "ignored_at": now_ts,
            }
            library.set_keep(_cfg(), item_id, True, username, store)
            if mode != "live":
                fixes._FIXTURE_IGNORED[item_id] = meta
            elif store is not None:
                store.set_fix_ignored(item_id, meta)
            if store is not None:
                store.set_keep_meta(item_id, {
                    "title": meta["title"],
                    "subtitle": g_label,
                    "kind": "fix",
                    "bytes": meta["bytes"],
                    "path": meta["path"],
                    "group_label": g_label,
                })
            items_out.append(meta)
    else:
        library.unkeep_many(_cfg(), ids, store)
        _clear_kept_extras(ids)
    found = _library_fixes(mode, data)
    return jsonify({
        "ok": True,
        "id": ids[0],
        "ids": ids,
        "items": items_out,
        "ignored": ignored,
        "fixable": int(found.get("fixable") or 0),
        "count": int(found.get("count") or 0),
    })


def _require_delete():
    cfg = _cfg()
    if not cfg.delete_allowed:
        return jsonify({"error": "Deletion is disabled until a password is set."}), 403
    if not _check_csrf():
        return jsonify({"error": "missing CSRF token"}), 400
    return None


@bp.route("/api/remove/plan", methods=["POST"])
def api_remove_plan():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    try:
        selection = removal.normalise_selection(_json_dict().get("items"))
        entries = _copy_entries(model.library_entries())
        _apply_keeps(entries)
        # plan() rebuilds the library; kept flags from the file must already be saved.
        planned = removal.plan(_cfg(), selection, _store())
    except removal.RemovalError as exc:
        log.warning("Removal plan rejected (%d): %s", exc.status, exc)
        return jsonify({"error": str(exc)}), exc.status
    except library.LibraryError as exc:
        log.warning("Removal plan failed (502): %s", exc)
        return jsonify({"error": str(exc)}), 502
    return jsonify(planned)


@bp.route("/api/remove", methods=["POST"])
def api_remove():
    denied = _require_delete()
    if denied:
        return denied
    _mode, error = _prepare()
    if error:
        return jsonify({"error": error}), 502
    try:
        selection = removal.normalise_selection(_json_dict().get("items"))
        result = removal.execute(_cfg(), selection, _store())
    except removal.RemovalError as exc:
        return jsonify({"error": str(exc)}), exc.status
    except library.LibraryError as exc:
        return jsonify({"error": str(exc)}), 502
    except ServiceError as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify(result)


def _cached_art(body, content_type, max_age: int = 2592000):
    etag = '"%s"' % hashlib.sha1(body if isinstance(body, bytes) else body.encode("utf-8")).hexdigest()
    headers = {
        "Content-Type": content_type,
        "Cache-Control": "private, no-cache" if max_age <= 0 else "private, max-age=%d" % int(max_age),
        "ETag": etag,
    }
    if request.headers.get("If-None-Match") == etag:
        return "", 304, headers
    return body, 200, headers


@bp.route("/avatar/<user_id>")
def avatar(user_id):
    if library.source_of(_cfg()) != "live":
        abort(404)
    cached = library.avatar_bytes(_cfg(), str(user_id))
    if not cached:
        abort(404)
    return _cached_art(cached[0], cached[1])


@bp.route("/art/<entry_id>")
def art(entry_id):
    if not entry_id or len(entry_id) > 128 or "/" in entry_id or "\\" in entry_id or ".." in entry_id:
        abort(404)
    mode = library.source_of(_cfg())
    tried_live = False
    if mode == "live":
        tried_live = True
        try:
            cached = library.poster_bytes(_cfg(), _store(), entry_id)
        except (ServiceError, OSError):
            cached = None
        if cached:
            body, content_type = cached
            return _cached_art(body, content_type)
    mode, error = _prepare()
    if mode == "live" and not error and not tried_live:
        try:
            cached = library.poster_bytes(_cfg(), _store(), entry_id)
        except (ServiceError, OSError):
            cached = None
        if cached:
            body, content_type = cached
            return _cached_art(body, content_type)
    spec = model.art_spec(entry_id)
    if spec is None:
        spec = {"title": "Poster", "year": "", "hue": 210, "variant": 0, "kind": "movie"}
    body = render_template("preview/poster.svg", **spec)
    return _cached_art(body, "image/svg+xml", max_age=0 if mode == "live" else 2592000)


@bp.app_template_filter("size")
def size_filter(value):
    return model.format_size(value)


@bp.app_template_filter("compact")
def compact_filter(value):
    return model.format_size_compact(value)


@bp.app_template_filter("count")
def count_filter(value):
    return model.format_count(value)


@bp.app_template_filter("showname")
def showname_filter(value):
    return model.display_name(value)


@bp.app_template_filter("breakable")
def breakable_filter(value):
    """Let long filenames wrap after separators instead of mid-token."""
    text = str(escape(value or ""))
    for sep in ("/", ".", "_", "-"):
        text = text.replace(sep, sep + "<wbr>")
    return Markup(text)


@bp.app_template_filter("filename_parts")
def filename_parts_filter(value):
    """Split a download name so the extension can stay visible beside an ellipsis."""
    name = str(value or "")
    lower = name.lower()
    for ext in (".mkv.part", ".mp4.part", ".avi.part", ".m4v.part", ".part"):
        if lower.endswith(ext):
            return name[: -len(ext)], name[-len(ext) :]
    if "." in name[1:]:
        stem, ext = name.rsplit(".", 1)
        return stem + ".", ext
    return name, ""


@bp.app_template_filter("ago")
def ago_filter(value):
    return model.format_ago(value)


@bp.app_template_filter("day")
def day_filter(value):
    return model.format_day(value)


def register_redirects(app):
    @app.route("/preview")
    @app.route("/preview/")
    @app.route("/preview/<path:rest>")
    def preview_redirect(rest=""):
        clean = (rest or "").lstrip("/")
        if "\\" in clean or "\r" in clean or "\n" in clean:
            clean = ""
        target = "/" + clean if clean else "/"
        mapping = {
            "/api/directories": "/api/library/directories",
            "/api/history": "/api/library/history",
        }
        target = mapping.get(target, target)
        query = request.query_string.decode("utf-8", "replace")
        if query:
            target += "?" + query
        root = auth_mod.app_root(request, _cfg())
        prefix = root.rstrip("/")
        candidate = (prefix + target) if prefix else target
        return redirect(auth_mod.safe_next_url(candidate, root), code=302)
