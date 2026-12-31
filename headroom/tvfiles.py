"""Walk TV folders and attribute every episode file on disk.

A show is a Sonarr series when the file sits in that series folder, otherwise
the Plex show for that folder, otherwise the folder name. Season 0 is Specials.
Sizes come from files that exist now.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from typing import Any, Dict, List, Optional, Tuple

from . import match

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg")
EPISODE_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
MULTI_EP_RE = re.compile(r"[Ss]\d{1,2}[ ._-]*[Ee]\d{1,3}(?:[ ._-]*-[ ._-]*[Ee]?\d{1,3}|[ ._-]*[Ee]\d{1,3})")
MULTI_PART_RE = re.compile(r"(?:^|[ ._-])(?:part|pt|cd|disc|disk)[ ._-]*\d+(?:$|[ ._-])", re.I)
EXTRAS_DIRS = {"extras", "extra", "featurettes", "behind the scenes", "deleted scenes", "scenes", "shorts", "interviews", "trailers", "other"}
SEASON_DIR_RE = re.compile(r"^(?:season|series|s)[ ._-]*0*(\d{1,2})$", re.I)
SKIP_NAMES = (".part", ".cyberducksegment")


def tv_roots(plex_sections, series=None) -> List[str]:
    roots = []
    for section in plex_sections or []:
        kind = section.get("section_type")
        name = str(section.get("name") or "").lower()
        if kind in (2, "2") or "tv" in name or "show" in name:
            for root in section.get("roots") or []:
                path = match.norm_path(root)
                if path and path not in roots:
                    roots.append(path)
    if not roots:
        for show in series or []:
            folder = os.path.dirname(match.norm_path(show.get("path") or ""))
            if folder and folder not in roots:
                roots.append(folder)
    return roots


def show_folder(path: str, roots: List[str]) -> str:
    """The folder directly under a TV root. Never the TV root itself."""
    target = match.norm_path(path)
    for root in roots or []:
        base = match.norm_path(root)
        if not base:
            continue
        if target == base:
            return ""
        if target.startswith(base + os.sep):
            first = target[len(base) + 1:].split(os.sep)[0]
            return os.path.join(base, first) if first else ""
    parent = os.path.dirname(target)
    if parent and parent not in (roots or []):
        return parent
    return ""


def parse_episode(path: str) -> Tuple[Optional[int], Optional[int]]:
    name = os.path.basename(path)
    hit = EPISODE_RE.search(name)
    if hit:
        return int(hit.group(1)), int(hit.group(2))
    folder = os.path.basename(os.path.dirname(path))
    season_hit = SEASON_DIR_RE.match(folder.strip())
    if season_hit:
        return int(season_hit.group(1)), None
    if folder.lower() in ("specials", "special"):
        return 0, None
    return None, None


def _video(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(SKIP_NAMES) or lower.endswith(".nfo"):
        return False
    return lower.endswith(VIDEO_EXT)


def _is_season_dir(name: str) -> bool:
    low = name.strip().lower()
    return bool(SEASON_DIR_RE.match(low)) or low in ("specials", "special")


def _skip_dup_candidate(row: Dict) -> bool:
    name = row.get("name") or os.path.basename(row.get("path") or "")
    stem = os.path.splitext(name)[0]
    if MULTI_EP_RE.search(stem) or MULTI_PART_RE.search(stem):
        return True
    parts = [p.lower() for p in (row.get("path") or "").split(os.sep)]
    if any(p in EXTRAS_DIRS for p in parts[:-1]):
        return True
    return False


def walk(roots, series, plex_shows, mappings=None) -> Dict[str, Any]:
    """Return episode files, show folders, and extra copies of the same episode."""
    roots = [match.norm_path(root) for root in (roots or []) if root and os.path.isdir(root)]
    # Remove duplicate roots while preserving order.
    dedup_roots = []
    for root in roots:
        if root not in dedup_roots:
            dedup_roots.append(root)
    roots = dedup_roots
    root_set = set(roots)

    series_by_folder = {}
    tracked_paths = set()
    for show in series or []:
        folder = match.norm_path(show.get("path") or "")
        if folder:
            series_by_folder[folder] = show
        for ep_file in show.get("episodeFiles") or []:
            ep_path = match.norm_path(ep_file.get("path") or "") if isinstance(ep_file, dict) else ""
            if ep_path:
                tracked_paths.add(ep_path)
    plex_by_folder = {}
    for show in plex_shows or []:
        for path in show.get("files") or []:
            folder = show_folder(match.rewrite_path(path, mappings), roots)
            if folder:
                plex_by_folder.setdefault(folder, show)
        folder = show_folder(match.rewrite_path(show.get("path") or "", mappings), roots)
        if folder:
            plex_by_folder.setdefault(folder, show)

    files = []
    folders = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            folder = match.norm_path(os.path.join(root, name))
            if not folder or folder in root_set:
                continue
            if not os.path.isdir(folder) or os.path.islink(folder):
                continue
            if name.lower().endswith(".cyberducksegment") or name.lower() in EXTRAS_DIRS:
                continue
            folders[folder] = name
            for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
                dirnames[:] = [
                    child for child in dirnames
                    if not child.startswith(".")
                    and child.lower() not in EXTRAS_DIRS
                    and not child.lower().endswith(".cyberducksegment")
                    and not os.path.islink(os.path.join(dirpath, child))
                    and match.norm_path(os.path.join(dirpath, child)) not in root_set
                ]
                for filename in filenames:
                    if not _video(filename):
                        continue
                    full = match.norm_path(os.path.join(dirpath, filename))
                    try:
                        info = os.lstat(full)
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                        continue
                    season, episode = parse_episode(full)
                    # Derive parent_group so category subfolders (e.g. /TV/Anime/Naruto/S01E01.mkv)
                    # don't collapse distinct shows together during duplicate detection.
                    parent_dir = match.norm_path(os.path.dirname(full))
                    if _is_season_dir(os.path.basename(parent_dir)):
                        show_dir = match.norm_path(os.path.dirname(parent_dir))
                    else:
                        show_dir = parent_dir
                    files.append({
                        "path": full,
                        "bytes": int(info.st_size),
                        "folder": folder,
                        "show_dir": show_dir,
                        "inode": (info.st_dev, info.st_ino),
                        "season": season,
                        "episode": episode,
                        "name": filename,
                        "tracked": full in tracked_paths,
                    })

    shows = []
    by_folder = {}
    for row in files:
        by_folder.setdefault(row["folder"], []).append(row)
    for folder, rows in by_folder.items():
        series_hit = series_by_folder.get(folder)
        plex_hit = plex_by_folder.get(folder)
        title = ""
        series_id = None
        rating_key = ""
        year = 0
        tvdb = ""
        if series_hit:
            title = series_hit.get("title") or ""
            series_id = series_hit.get("id")
            year = int(series_hit.get("year") or 0)
            tvdb = str(series_hit.get("tvdbId") or "")
        elif plex_hit:
            title = plex_hit.get("title") or ""
            rating_key = str(plex_hit.get("rating_key") or "")
            year = int(plex_hit.get("year") or 0)
        if not title:
            title = folders.get(folder) or os.path.basename(folder)
        shows.append({
            "folder": folder,
            "title": title,
            "year": year,
            "series_id": series_id,
            "rating_key": rating_key,
            "tvdb": tvdb,
            "guids": list((plex_hit or {}).get("guids") or []),
            "guid": (plex_hit or {}).get("guid") or "",
            "section_id": str((plex_hit or {}).get("section_id") or ""),
            "bytes": sum(int(row["bytes"]) for row in rows),
            "files": rows,
            "managed": bool(series_hit),
            "in_plex": bool(plex_hit),
        })
    shows.sort(key=lambda row: (-int(row["bytes"]), row["title"]))
    plex_paths = []
    for show in plex_shows or []:
        for path in show.get("files") or []:
            rewritten = match.norm_path(match.rewrite_path(path, mappings))
            if rewritten:
                plex_paths.append(rewritten)
    return {
        "roots": roots, "files": files, "shows": shows,
        "duplicates": _duplicates(shows), "plex_paths": plex_paths,
    }


def _duplicates(shows: List[Dict]) -> List[Dict]:
    copies = []
    for show in shows:
        groups = {}
        for row in show.get("files") or []:
            if row.get("season") is None or row.get("episode") is None:
                continue
            if _skip_dup_candidate(row):
                continue
            # Group by actual show_dir when present so category subfolders never collide.
            show_dir = row.get("show_dir") or show.get("folder") or ""
            key = (show_dir, int(row["season"]), int(row["episode"]))
            groups.setdefault(key, []).append(row)
        for (_show_dir, season, episode), rows in groups.items():
            if len(rows) < 2:
                continue
            # Deduplicate hardlinks pointing to the exact same inode.
            unique_rows = []
            seen_inodes = set()
            for row in rows:
                ino = row.get("inode")
                if ino is not None:
                    if ino in seen_inodes:
                        continue
                    seen_inodes.add(ino)
                unique_rows.append(row)
            if len(unique_rows) < 2:
                continue
            # Prefer Sonarr-tracked file as kept copy, then largest size.
            ordered = sorted(unique_rows, key=lambda row: (0 if row.get("tracked") else 1, -int(row["bytes"]), row["path"]))
            kept = ordered[0]
            for extra in ordered[1:]:
                copies.append({
                    "id": "tvcopy-" + hashlib.sha1(match.norm_path(extra["path"]).encode("utf-8")).hexdigest()[:16],
                    "title": "%s · S%02dE%02d" % (show.get("title") or "Show", season, episode),
                    "path": extra["path"],
                    "bytes": int(extra["bytes"]),
                    "files": [extra["path"]],
                    "kind": "copy",
                    "media": "tv",
                    "kept_path": kept["path"],
                    "kept_label": os.path.basename(kept["path"]),
                })
    copies.sort(key=lambda row: -int(row["bytes"]))
    return copies


def season_bytes(show: Dict, number: int) -> Tuple[int, int]:
    rows = [
        row for row in (show.get("files") or [])
        if row.get("season") == number
    ]
    return sum(int(row["bytes"]) for row in rows), len(rows)


def plex_show_rows(plex_items, mappings=None) -> List[Dict]:
    shows = {}
    episodes = []
    for item in (plex_items or {}).values():
        kind = item.get("metadata_type")
        if kind in (2, "2"):
            shows[str(item.get("rating_key") or "")] = {
                "rating_key": str(item.get("rating_key") or ""),
                "title": item.get("title") or "",
                "year": item.get("year") or 0,
                "files": [],
                "guids": list(item.get("guids") or []),
                "guid": item.get("guid") or "",
                "section_id": str(item.get("library_section_id") or ""),
                "path": "",
            }
        elif kind in (4, "4"):
            episodes.append(item)
    seasons = {}
    for item in (plex_items or {}).values():
        if item.get("metadata_type") in (3, "3"):
            seasons[str(item.get("rating_key") or "")] = str(item.get("parent_id") or "")
    for item in episodes:
        parent = seasons.get(str(item.get("parent_id") or "")) or str(item.get("grandparent_id") or "")
        show = shows.get(parent)
        if not show:
            continue
        for path in item.get("files") or []:
            rewritten = match.rewrite_path(path, mappings)
            show["files"].append(rewritten)
            if not show["path"]:
                show["path"] = os.path.dirname(rewritten)
    return list(shows.values())
