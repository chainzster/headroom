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


def safe_refresh_and_empty_trash(base_url: str, token: str, media_type: str = "",
                                 folder: str = "", verify_paths: Optional[List[str]] = None,
                                 section_id: str = "", delay: float = 4.0) -> bool:
    """Refresh matching Plex section(s), wait briefly, then empty trash only if mount roots are live."""
    if not base_url or not token:
        return False
    all_sections = sections(base_url, token)
    if section_id:
        targets = [s for s in all_sections if s.get("key") == str(section_id)]
    else:
        pool = [s for s in all_sections if not media_type or s.get("type") == media_type]
        matched = []
        if folder:
            best_len = -1
            for s in pool:
                for loc in s.get("locations") or []:
                    if _path_under(folder, loc) and len(os.path.normpath(loc)) > best_len:
                        best_len = len(os.path.normpath(loc))
                        matched = [s]
        targets = matched or pool
    if not targets:
        return False
    for sec in targets:
        scan_path = folder if (folder and any(_path_under(folder, loc) for loc in sec.get("locations") or [])) else ""
        try:
            refresh_section(base_url, token, sec["key"], path=scan_path)
        except ServiceError as exc:
            log.warning("Plex refresh failed for section %s: %s", sec.get("key"), exc)
    if delay > 0:
        time.sleep(delay)
    if verify_paths and not any(p and os.path.exists(p) for p in verify_paths):
        log.warning("Skipping Plex emptyTrash because none of the replacement paths exist yet: %s", verify_paths)
        return False
    emptied = False
    for sec in targets:
        if not _location_ready(sec.get("locations") or []):
            log.warning("Skipping Plex emptyTrash for section %s because no library root is mounted/non-empty", sec.get("key"))
            continue
        empty_trash(base_url, token, sec["key"])
        emptied = True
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
