"""Refresh a Plex library section after files are removed directly."""

from __future__ import annotations

import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

from .servarr import ServiceError, request_bytes

log = logging.getLogger("headroom.plex")


def token_near_db(db_path: str) -> str:
    """Read PlexOnlineToken from Preferences.xml beside the library database."""
    if not db_path:
        return ""
    folder = os.path.dirname(os.path.abspath(db_path))
    # .../Plug-in Support/Databases/file.db -> Plex Media Server/Preferences.xml
    for _ in range(4):
        candidate = os.path.join(folder, "Preferences.xml")
        if os.path.isfile(candidate):
            return _token_from_prefs(candidate)
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return ""


def _safe_id(value: str, label: str = "id") -> str:
    text = str(value or "").strip()
    if not text or not text.isdigit():
        raise ServiceError("Plex", "Invalid Plex %s" % label)
    return urllib.parse.quote(text, safe="")


def refresh_section(base_url: str, token: str, section_id: str, path: str = "") -> None:
    if not base_url or not token or not section_id:
        raise ServiceError("Plex", "Plex refresh needs a server address, token and section")
    url = base_url.rstrip("/") + "/library/sections/%s/refresh" % _safe_id(section_id, "section")
    if path:
        url += "?" + urllib.parse.urlencode({"path": path})
    request_bytes("Plex", url, headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))


def sections(base_url: str, token: str) -> List[Dict[str, Any]]:
    if not base_url or not token:
        raise ServiceError("Plex", "Plex sections need a server address and token")
    url = base_url.rstrip("/") + "/library/sections"
    raw, _ctype = request_bytes("Plex", url, headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ServiceError("Plex", "Plex returned unreadable section XML") from None
    out: List[Dict[str, Any]] = []
    for node in root.findall("Directory"):
        locs = [loc.attrib.get("path") or "" for loc in node.findall("Location") if loc.attrib.get("path")]
        out.append({
            "key": str(node.attrib.get("key") or ""),
            "type": str(node.attrib.get("type") or ""),
            "title": str(node.attrib.get("title") or ""),
            "locations": locs,
        })
    return out


def empty_trash(base_url: str, token: str, section_id: str) -> None:
    if not base_url or not token or not section_id:
        raise ServiceError("Plex", "Plex empty trash needs a server address, token and section")
    url = base_url.rstrip("/") + "/library/sections/%s/emptyTrash" % _safe_id(section_id, "section")
    request_bytes("Plex", url, method="PUT", headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))


def _path_under(path: str, root: str) -> bool:
    if not path or not root:
        return False
    p = os.path.normpath(path)
    r = os.path.normpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _location_ready(locations: List[str]) -> bool:
    for loc in locations or []:
        try:
            if loc and os.path.isdir(loc) and bool(os.listdir(loc)):
                return True
        except OSError:
            continue
    return False


def find_section_for_folder(all_sections: List[Dict[str, Any]], folder: str = "",
                            media_type: str = "", section_id: str = "") -> List[Dict[str, Any]]:
    """Select the tightest matching Plex section(s) for a folder or media_type."""
    if section_id:
        return [s for s in all_sections if s.get("key") == str(section_id)]
    pool = [s for s in all_sections if not media_type or s.get("type") == media_type]
    if folder:
        matched: List[Dict[str, Any]] = []
        best_len = -1
        for s in pool:
            for loc in s.get("locations") or []:
                if _path_under(folder, loc) and len(os.path.normpath(loc)) > best_len:
                    best_len = len(os.path.normpath(loc))
                    matched = [s]
        if matched:
            return matched
    return pool


def _parse_folder_items(root: ET.Element, folder: str, include_deleted: bool = False) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for node in list(root):
        is_deleted = bool(node.attrib.get("deletedAt"))
        if is_deleted and not include_deleted:
            continue
        matched_files: List[str] = []
        for media in node.iter("Media"):
            if media.attrib.get("deletedAt") and not include_deleted:
                continue
            for part in media.iter("Part"):
                if part.attrib.get("deletedAt") and not include_deleted:
                    continue
                part_file = part.attrib.get("file") or ""
                if part_file and _path_under(part_file, folder):
                    matched_files.append(part_file)
        if not matched_files:
            continue
        try:
            added_at = int(node.attrib.get("addedAt") or 0)
        except (TypeError, ValueError):
            added_at = 0
        try:
            year = int(node.attrib.get("year") or 0)
        except (TypeError, ValueError):
            year = 0
        items.append({
            "ratingKey": str(node.attrib.get("ratingKey") or ""),
            "title": str(node.attrib.get("title") or ""),
            "year": year,
            "guid": str(node.attrib.get("guid") or ""),
            "addedAt": added_at,
            "type": str(node.attrib.get("type") or ""),
            "deleted": is_deleted,
            "files": matched_files,
        })
    return items


def find_items_in_folder(base_url: str, token: str, section_id: str, folder: str,
                         media_type: str = "movie", title: str = "",
                         include_deleted: bool = False) -> List[Dict[str, Any]]:
    """Return Plex movie or episode items whose Part files live under folder."""
    if not base_url or not token or not section_id or not folder:
        return []
    sec = _safe_id(section_id, "section")
    base = base_url.rstrip("/") + "/library/sections/%s/all" % sec

    def _fetch(query: Optional[Dict[str, str]] = None) -> ET.Element:
        url = base + ("?" + urllib.parse.urlencode(query) if query else "")
        raw, _ctype = request_bytes("Plex", url, headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))
        return ET.fromstring(raw)

    try:
        if media_type == "show":
            if title:
                found = _parse_folder_items(_fetch({"type": "4", "show.title": title}), folder, include_deleted=include_deleted)
                if found:
                    return found
            recent = _parse_folder_items(
                _fetch({"type": "4", "sort": "addedAt:desc", "X-Plex-Container-Start": "0", "X-Plex-Container-Size": "250"}),
                folder, include_deleted=include_deleted)
            if recent:
                return recent
            return _parse_folder_items(_fetch({"type": "4"}), folder, include_deleted=include_deleted)
        # Movie section: try title filter first, then full section (unmatched movies may have altered titles).
        if title:
            found = _parse_folder_items(_fetch({"title": title}), folder, include_deleted=include_deleted)
            if found:
                return found
        return _parse_folder_items(_fetch(), folder, include_deleted=include_deleted)
    except (ServiceError, ET.ParseError):
        return []


def item_added_at_for_folder(base_url: str, token: str, folder: str,
                             media_type: str = "movie", title: str = "") -> int:
    """Return the earliest existing Plex addedAt timestamp for files in folder, or 0 if unavailable."""
    if not base_url or not token or not folder:
        return 0
    try:
        all_sections = sections(base_url, token)
        targets = find_section_for_folder(all_sections, folder=folder, media_type=media_type)
        if not targets:
            return 0
        items = find_items_in_folder(
            base_url, token, targets[0]["key"], folder,
            media_type=media_type or str(targets[0].get("type") or "movie"),
            title=title, include_deleted=True,
        )
        stamps = [int(it["addedAt"]) for it in items if int(it.get("addedAt") or 0) > 0]
        return min(stamps) if stamps else 0
    except Exception:
        return 0


def auto_match_item(base_url: str, token: str, rating_key: str,
                    title: str, year: Optional[int] = None) -> bool:
    """Match an unmatched Plex item via /matches?manual=1 and PUT /match."""
    if not base_url or not token or not rating_key or not title:
        return False
    rk = _safe_id(rating_key, "ratingKey")
    query: Dict[str, str] = {"manual": "1", "title": str(title).strip()}
    if year:
        query["year"] = str(int(year))
    matches_url = base_url.rstrip("/") + "/library/metadata/%s/matches?%s" % (rk, urllib.parse.urlencode(query))
    raw, _ctype = request_bytes("Plex", matches_url, headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return False
    candidates = [node for node in root.findall("SearchResult") if node.attrib.get("guid")]
    if not candidates:
        return False
    chosen = candidates[0]
    if year:
        target_year = str(int(year))
        for cand in candidates:
            if str(cand.attrib.get("year") or "") == target_year:
                chosen = cand
                break
    guid = str(chosen.attrib.get("guid") or "")
    name = str(chosen.attrib.get("name") or title)
    if not guid:
        return False
    match_url = base_url.rstrip("/") + "/library/metadata/%s/match?%s" % (
        rk, urllib.parse.urlencode({"guid": guid, "name": name}))
    request_bytes("Plex", match_url, method="PUT", headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))
    return True


def set_added_at(base_url: str, token: str, section_id: str, rating_key: str,
                 added_at: int, item_type: int = 1) -> bool:
    """Update an item's addedAt timestamp via Plex's section edit endpoint."""
    if not base_url or not token or not section_id or not rating_key or int(added_at or 0) <= 0:
        return False
    sec = _safe_id(section_id, "section")
    rk = _safe_id(rating_key, "ratingKey")
    qs = urllib.parse.urlencode({
        "type": str(int(item_type)),
        "id": rk,
        "addedAt.value": str(int(added_at)),
    })
    url = base_url.rstrip("/") + "/library/sections/%s/all?%s" % (sec, qs)
    request_bytes("Plex", url, method="PUT", headers={"X-Plex-Token": token}, timeout=20, secrets=(token,))
    return True


def _restore_added_at(base_url: str, token: str, section_id: str, items: List[Dict[str, Any]],
                      orig_added_at: int, media_type: str) -> int:
    if int(orig_added_at or 0) <= 0:
        return 0
    item_type = 4 if media_type == "show" else 1
    restored = 0
    for it in items:
        rk = str(it.get("ratingKey") or "")
        cur_added = int(it.get("addedAt") or 0)
        if rk and cur_added > int(orig_added_at) + 60:
            try:
                if set_added_at(base_url, token, section_id, rk, int(orig_added_at), item_type=item_type):
                    restored += 1
            except ServiceError as exc:
                log.warning("Could not restore Plex addedAt for %s: %s", rk, exc)
    return restored


def _verify_seen_in_items(items: List[Dict[str, Any]], verify_paths: Optional[List[str]]) -> bool:
    if not items:
        return False
    if not verify_paths:
        return True
    norms = {os.path.normcase(os.path.normpath(p)) for p in verify_paths if p}
    bases = {os.path.normcase(os.path.basename(p)) for p in verify_paths if p}
    for it in items:
        for f in it.get("files") or []:
            nf = os.path.normcase(os.path.normpath(f))
            if nf in norms or os.path.normcase(os.path.basename(nf)) in bases:
                return True
    return False


def safe_refresh_and_empty_trash(base_url: str, token: str, media_type: str = "",
                                 folder: str = "", verify_paths: Optional[List[str]] = None,
                                 section_id: str = "", delay: float = 4.0,
                                 *, title: str = "", year: Optional[int] = None,
                                 orig_added_at: int = 0, skip_empty_trash: bool = False,
                                 wait_for_scan: bool = False, poll_timeout: float = 20.0) -> bool:
    """Refresh matching Plex section(s), optionally wait/auto-match/restore addedAt, then safely empty trash."""
    if not base_url or not token:
        return False
    all_sections = sections(base_url, token)
    targets = find_section_for_folder(all_sections, folder=folder, media_type=media_type, section_id=section_id)
    if not targets:
        return False
    for sec in targets:
        scan_path = folder if (folder and any(_path_under(folder, loc) for loc in sec.get("locations") or [])) else ""
        try:
            refresh_section(base_url, token, sec["key"], path=scan_path)
        except ServiceError as exc:
            log.warning("Plex refresh failed for section %s: %s", sec.get("key"), exc)

    if verify_paths and not any(p and os.path.exists(p) for p in verify_paths):
        log.warning("Skipping Plex emptyTrash because none of the replacement paths exist yet: %s", verify_paths)
        return False

    scanned_by_sec: Dict[str, List[Dict[str, Any]]] = {}
    if wait_for_scan and folder:
        deadline = time.monotonic() + max(0.0, float(poll_timeout))
        initial_wait = min(max(0.0, float(delay)), 3.0)
        if initial_wait > 0:
            time.sleep(initial_wait)
        for sec in targets:
            sec_type = media_type or str(sec.get("type") or "movie")
            found_items: List[Dict[str, Any]] = []
            while True:
                found_items = find_items_in_folder(
                    base_url, token, sec["key"], folder, media_type=sec_type, title=title, include_deleted=False)
                if _verify_seen_in_items(found_items, verify_paths):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(min(2.5, max(0.1, deadline - time.monotonic())))
            # Auto-match any newly scanned movie that Plex left unmatched (local://) BEFORE emptyTrash.
            if sec_type == "movie" and title and found_items:
                matched_any = False
                for it in found_items:
                    if str(it.get("guid") or "").startswith("local://") and it.get("ratingKey"):
                        try:
                            if auto_match_item(base_url, token, it["ratingKey"], title, year=year):
                                matched_any = True
                                log.info("Auto-matched Plex movie %s (%s) to %r", it["ratingKey"], folder, title)
                        except ServiceError as exc:
                            log.warning("Plex auto-match failed for %s: %s", it["ratingKey"], exc)
                if matched_any:
                    if delay > 0:
                        time.sleep(min(2.0, delay))
                    found_items = find_items_in_folder(
                        base_url, token, sec["key"], folder, media_type=sec_type, title=title, include_deleted=False)
            if orig_added_at > 0 and found_items:
                _restore_added_at(base_url, token, sec["key"], found_items, orig_added_at, sec_type)
            scanned_by_sec[sec["key"]] = found_items
    elif delay > 0:
        time.sleep(delay)

    if skip_empty_trash:
        return True

    emptied = False
    for sec in targets:
        if not _location_ready(sec.get("locations") or []):
            log.warning("Skipping Plex emptyTrash for section %s because no library root is mounted/non-empty", sec.get("key"))
            continue
        if wait_for_scan and folder:
            sec_items = scanned_by_sec.get(sec["key"]) or []
            if not _verify_seen_in_items(sec_items, verify_paths):
                log.warning("Skipping Plex emptyTrash for section %s because replacement in %s is not yet visible in Plex", sec.get("key"), folder)
                continue
        empty_trash(base_url, token, sec["key"])
        emptied = True
        if wait_for_scan and folder and orig_added_at > 0:
            sec_type = media_type or str(sec.get("type") or "movie")
            after_items = find_items_in_folder(
                base_url, token, sec["key"], folder, media_type=sec_type, title=title, include_deleted=False)
            _restore_added_at(base_url, token, sec["key"], after_items, orig_added_at, sec_type)
    return emptied


def _token_from_prefs(path: str) -> str:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return ""
    return str(root.attrib.get("PlexOnlineToken") or "")


def section_has_file(base_url: str, token: str, section_id: str, path: str, title: str = "") -> Optional[bool]:
    """Return True if Plex reports a media Part matching path (or parent+basename) in section_id."""
    if not base_url or not token or not section_id or not path:
        return False
    target = os.path.normcase(os.path.normpath(path))
    target_tail = os.path.join(os.path.basename(os.path.dirname(target)), os.path.basename(target))
    root_url = base_url.rstrip("/")
    try:
        sec = _safe_id(section_id, "section")
    except ServiceError:
        return False
    section_url = root_url + "/library/sections/%s/all" % sec

    def fetch(url: str, query=None):
        if query:
            url += "?" + urllib.parse.urlencode(query)
        raw, _content_type = request_bytes(
            "Plex", url, headers={"X-Plex-Token": token}, timeout=15, secrets=(token,))
        return ET.fromstring(raw)

    def contains(root) -> bool:
        for element in list(root):
            if element.attrib.get("deletedAt"):
                continue
            for media in element.iter("Media"):
                if media.attrib.get("deletedAt"):
                    continue
                for part in media.iter("Part"):
                    if part.attrib.get("deletedAt"):
                        continue
                    part_file = part.attrib.get("file") or ""
                    if not part_file:
                        continue
                    norm = os.path.normcase(os.path.normpath(part_file))
                    if norm == target:
                        return True
                    tail = os.path.join(os.path.basename(os.path.dirname(norm)), os.path.basename(norm))
                    if target_tail and os.path.basename(target) and tail == target_tail:
                        return True
        return False

    try:
        root = fetch(section_url, {"title": title} if title else {})
        if contains(root):
            return True
        children = list(root)
        if title and not children:
            view_group = str(root.attrib.get("viewGroup") or "").lower()
            if view_group == "show":
                recent = fetch(section_url, {
                    "type": "4",
                    "sort": "addedAt:desc",
                    "X-Plex-Container-Start": "0",
                    "X-Plex-Container-Size": "200",
                })
                if contains(recent):
                    return True
            else:
                if contains(fetch(section_url)):
                    return True
            return False
        # A TV section lists shows, which do not contain episode file paths.
        shows = [el for el in children if el.tag == "Directory" and el.attrib.get("type") == "show"]
        if shows:
            if not title:
                return contains(fetch(section_url, {"type": "4"}))
            # One filtered request returns the episodes of every matching show.
            episodes = fetch(section_url, {"type": "4", "show.title": title})
            if contains(episodes):
                return True
            # Filtered episode results may omit a show whose title Plex matched differently.
            found = {el.attrib.get("grandparentRatingKey") for el in episodes}
            checked = 0
            for show in shows:
                key = str(show.attrib.get("ratingKey") or "").strip()
                if key and key.isdigit() and key not in found:
                    if checked >= 5:
                        break
                    checked += 1
                    leaves = fetch(root_url + "/library/metadata/%s/allLeaves" % urllib.parse.quote(key, safe=""))
                    if contains(leaves):
                        return True
        return False
    except ServiceError:
        return None
    except ET.ParseError:
        return None
