"""Search for a smaller release and grab that release.

The current file stays in place until a replacement download exists. A failed
grab leaves the library untouched. If Radarr or Sonarr will not import the
smaller file over the current one, the old file is removed only after the
replacement download is on disk, then the import is retried. The title stays
monitored. There is no undo.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional
from collections import Counter
from contextvars import ContextVar

from . import library, match, push, transmission
from .config import Config
from .preview import model
from .radarr import Radarr
from .servarr import ServiceError
from .sonarr import Sonarr, attach_episode_files

# A candidate must be clearly smaller, and not a big resolution drop.
MIN_SAVE_RATIO = 0.15
RELEASE_SEARCH_TIMEOUT = 180
MANUAL_SEARCH_TIMEOUT = 55
_DIAG: ContextVar = ContextVar("replacement_diagnostics", default=None)
_STALL_SEARCH: ContextVar = ContextVar("replacement_stall_search", default=None)
_QUEUE_GAP = 15
_queue_checked = {"at": 0.0}


def _remaining_search_timeout(default: int = RELEASE_SEARCH_TIMEOUT, service: str = "Search") -> int:
    deadline = _SEARCH_DEADLINE.get()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 1.0:
        raise ReplaceError(
            f"{service} search timed out after {MANUAL_SEARCH_TIMEOUT}s. Try again.", 504)
    return max(2, min(default, int(remaining)))


class ReplaceError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        self.status = status
        super().__init__(message)


def _entry(item_id: str) -> Dict[str, Any]:
    for entry in model.library_entries():
        if entry.get("id") == item_id:
            return entry
        for season in entry.get("seasons") or []:
            if season.get("id") == item_id:
                row = dict(entry)
                row["season"] = season
                row["id"] = item_id
                row["kind"] = "season"
                row["bytes"] = season.get("bytes") or 0
                row["codec"] = season.get("codec") or entry.get("codec") or ""
                row["quality"] = season.get("quality") or ""
                row["_runtime_min"] = season.get("_runtime_min") or entry.get("_runtime_min") or 0
                row["_resolution"] = season.get("_resolution") or entry.get("_resolution") or ""
                return row
    context = _STALL_SEARCH.get()
    if context and context.get("item_id") == item_id and context.get("entry"):
        return dict(context["entry"])
    raise ReplaceError("Unknown title.", 404)


def _resolution_rank(text: Any) -> int:
    label = model.resolution_label(text) or str(text or "")
    if "2160" in label or "4k" in label.lower():
        return 2160
    if "1080" in label:
        return 1080
    if "720" in label:
        return 720
    if "480" in label or "576" in label:
        return 480
    return 0


def _swap_resolution_rank(text: Any) -> int:
    """Resolution for a swap. Unknown stays 0 instead of assuming 1080p."""
    if text in (None, "", 0, "0"):
        return 0
    label = model.oversized_resolution(text, None, None, str(text))
    if label == "2160p":
        return 2160
    if label == "1080p":
        return 1080
    if label == "720p":
        return 720
    if label == "480p":
        return 480
    return 0


def _codec_ok(release: Dict, want_efficient: bool) -> bool:
    if not want_efficient:
        return True
    family = model.codec_family(
        release.get("videoCodec")
        or ((release.get("quality") or {}).get("quality") or {}).get("name")
        or release.get("title")
    )
    title = str(release.get("title") or "").lower()
    if family in ("HEVC", "AV1"):
        return True
    return any(token in title for token in ("x265", "hevc", "h265", "h.265", "av1"))


def _release_hdr(release: Dict) -> bool:
    text = " ".join([
        str(release.get("title") or ""),
        str(release.get("qualityName") or ""),
        str(((release.get("quality") or {}).get("quality") or {}).get("name") or ""),
    ]).upper()
    return "HDR" in text or "DV" in text or "DOVI" in text


def _res_matches(res: int, current_res: int, allow_upgrade_res: bool = False) -> bool:
    if not current_res:
        return True
    if not res:
        return False
    if allow_upgrade_res and current_res < 1080:
        return current_res < res <= 1080
    return res == current_res


def _candidate(release: Dict, current_bytes: int, current_res: int,
               min_save: Optional[int] = None, expected: Optional[int] = None,
               hdr: bool = False, swap: bool = False,
               allow_upgrade_res: bool = False) -> Optional[Dict]:
    size = int(release.get("size") or 0)
    if size <= 0 or current_bytes <= 0:
        return None
    saved = current_bytes - size
    quality = ((release.get("quality") or {}).get("quality")) or {}
    res = _resolution_rank(quality.get("resolution") or release.get("qualityName") or release.get("title"))
    if swap:
        res = _swap_resolution_rank(
            quality.get("resolution") or release.get("qualityName") or release.get("title"))
        if size > int(current_bytes * 0.70):
            return None
        if expected and size > int(expected * 1.25):
            return None
        if not _res_matches(res, current_res, allow_upgrade_res):
            return None
    else:
        if min_save is not None:
            if saved < int(min_save):
                return None
        elif size > current_bytes * (1.0 - MIN_SAVE_RATIO):
            return None
        if current_res and res and res < current_res and not (current_res >= 2160 and res >= 1080):
            return None
    if hdr and not _release_hdr(release):
        return None
    codec_text = " ".join([str(release.get("videoCodec") or ""), str(release.get("title") or "")]).lower()
    codec = model.codec_family(release.get("videoCodec") or release.get("title"))
    if re.search(r"(?:^|[^a-z0-9])av1(?:[^a-z0-9]|$)", codec_text):
        codec = "AV1"
    elif re.search(r"(?:x265|h[ ._-]?265|hevc)", codec_text):
        codec = "HEVC"
    elif re.search(r"(?:x264|h[ ._-]?264|avc)", codec_text):
        codec = "H.264"
    elif not release.get("videoCodec"):
        codec = ""
    return {
        "guid": release.get("guid"),
        "indexer_id": release.get("indexerId"),
        "indexer": release.get("indexer") or "",
        "title": release.get("title") or "",
        "bytes": size,
        "saved_bytes": current_bytes - size,
        "codec": codec if codec != "Other" else (release.get("videoCodec") or ""),
        "resolution": model.resolution_label(quality.get("resolution")) or "",
        "seeders": int(release.get("seeders") or 0),
        "quality": quality.get("name") or "",
        "custom_format_score": int(release.get("customFormatScore") or 0),
    }


def _rank(rows: List[Dict], runtime_min: int = 0) -> List[Dict]:
    # Clean names first, healthy bitrate and quality tiers next, then the greatest saving.
    rows.sort(key=lambda row: (_release_preference(row, runtime_min), -int(row["saved_bytes"]),
                               -int(row["seeders"]), row["bytes"]))
    if rows:
        rows[0]["recommended"] = True
    return rows


def _target_save(entry: Dict, swap: bool) -> Optional[int]:
    if not swap:
        return None
    item_id = str(entry.get("id") or "")
    view = model._RUNTIME.get("view") or {}
    for row in view.get("oversized") or []:
        if row.get("id") == item_id and int(row.get("savings_bytes") or 0) > 0:
            return int(row["savings_bytes"])
    size = int(entry.get("bytes") or 0)
    runtime = int(entry.get("_runtime_min") or 0)
    resolution = entry.get("_resolution") or ""
    kind = "tv" if str(item_id).startswith("season-") else "movie"
    expected = model.oversized_expected(kind, runtime, resolution) if runtime and resolution else 0
    if expected and size > expected:
        return size - expected
    return max(int(size * MIN_SAVE_RATIO), 1)


def _is_timeout(exc: Exception) -> bool:
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text or getattr(exc, "status", None) in (408, 504)


def _no_release_reason(diag: Dict, efficient: bool, swap: bool) -> str:
    groups = diag.get("groups") or []
    if not any(raw for raw, _current, _res in groups):
        return "No releases from indexers"
    counts: Counter = Counter()
    for raw, current, current_res in groups:
        for release in raw:
            size = int(release.get("size") or 0)
            quality = ((release.get("quality") or {}).get("quality")) or {}
            res = _swap_resolution_rank(
                quality.get("resolution") or release.get("qualityName") or release.get("title"))
            blockers = _blocking_rejections(release)
            if size <= 0:
                reason = "Release size unknown"
            elif size >= current:
                reason = "Only larger releases"
            elif current_res and (res != current_res if (swap or efficient) else (res and res < current_res)):
                reason = "No releases at the same resolution" if (swap or efficient) else "Only lower-resolution releases"
            elif (swap or efficient) and size >= current:
                reason = "Only larger releases"
            elif efficient and not swap and not _codec_ok(release, True):
                reason = "No smaller HEVC or AV1 releases"
            elif blockers:
                if any("seeders" in b.lower() for b in blockers):
                    reason = "No seeded releases available"
                else:
                    reason = "Releases rejected by " + (diag.get("service") or "Radarr")
            elif swap and diag.get("hdr") and not _release_hdr(release):
                reason = "No HDR releases"
            elif swap or size >= current * (1 - MIN_SAVE_RATIO):
                reason = "Only releases that are not small enough"
            else:
                reason = "No suitable release available for download"
            counts[reason] += 1

    # Prefer the most informative explanation of otherwise comparable releases.
    all_rows = [(x, current) for raw, current, _res in groups for x in raw]
    if all(int(x.get("size") or 0) >= current > 0 for x, current in all_rows):
        return "Only larger releases"
    for priority in (
        "No seeded releases available",
        "Releases rejected by " + (diag.get("service") or "Radarr"),
        "No HDR releases",
        "Only releases that are not small enough",
    ):
        if counts[priority]:
            if priority.startswith("Releases rejected by"):
                details: Counter = Counter()
                for raw, current, current_res in groups:
                    for x in raw:
                        size = int(x.get("size") or 0)
                        if 0 < size < current:
                            quality = ((x.get("quality") or {}).get("quality")) or {}
                            res = _swap_resolution_rank(quality.get("resolution") or x.get("qualityName") or x.get("title"))
                            if current_res and res != current_res and (swap or efficient):
                                continue
                            if efficient and not swap and not _codec_ok(x, True):
                                continue
                            details.update(_blocking_rejections(x))
                if details:
                    return priority + ": " + details.most_common(1)[0][0]
            return priority
    return counts.most_common(1)[0][0] if counts else "No suitable releases"


def search(cfg: Config, item_id: str, efficient: bool = False, swap: bool = False,
           manual: bool = False) -> Dict[str, Any]:
    language_token = _LANGUAGE_CONTEXT.set(None)
    try:
        return _search_with_diagnostics(cfg, item_id, efficient, swap, manual=manual)
    finally:
        _LANGUAGE_CONTEXT.reset(language_token)


def _search_with_diagnostics(cfg: Config, item_id: str, efficient: bool = False, swap: bool = False,
                             manual: bool = False) -> Dict[str, Any]:
    diag = {
        "groups": [], "fallback": [],
        "service": "Sonarr" if str(item_id).startswith("season-") else "Radarr",
    }
    token = _DIAG.set(diag)
    deadline_token = None
    if manual and _SEARCH_DEADLINE.get() is None:
        deadline_token = _SEARCH_DEADLINE.set(time.monotonic() + MANUAL_SEARCH_TIMEOUT)
    try:
        return _search(cfg, item_id, efficient, swap, diag, manual=manual)
    finally:
        if deadline_token is not None:
            _SEARCH_DEADLINE.reset(deadline_token)
        _DIAG.reset(token)


def _manual_release_extras(diag: Dict, current: int, current_res: int, efficient: bool,
                           hdr: bool, swap: bool, runtime_min: int,
                           seen_guids: set, limit: int = 15, item_id: str = "") -> List[Dict]:
    extras: List[Dict] = []
    is_season = str(item_id).startswith("season-")

    def _add(row: Dict, warn: str) -> None:
        guid = str(row.get("guid") or "")
        if not guid or guid in seen_guids or row.get("indexer_id") is None:
            return
        item = dict(row)
        item["warning"] = warn
        item["recommended"] = False
        if is_season:
            item["full_season"] = True
        extras.append(item)
        seen_guids.add(guid)

    for fb in _rank(list(diag.get("fallback") or []), runtime_min):
        if int(fb.get("bytes") or 0) <= 0 or (current and int(fb.get("bytes") or 0) >= current):
            continue
        warn = _auto_swap_problem(fb, runtime_min=runtime_min, efficient=efficient, swap=swap)
        if not warn or warn == "No HEVC or AV1 release at the same resolution":
            warn = "Non-HEVC copy"
        _add(fb, warn)

    for raw_list, file_bytes, res_rank in diag.get("groups") or []:
        base_bytes = int((current or file_bytes or 0) if is_season else (file_bytes or current or 0))
        base_res = int(res_rank or current_res or 0)
        if len(extras) >= limit:
            break
        for rel in raw_list or []:
            if not isinstance(rel, dict):
                continue
            if is_season and not _is_season_pack(rel):
                continue
            size = int(rel.get("size") or 0)
            if size <= 0 or (base_bytes and size >= base_bytes):
                continue
            if _blocking_rejections(rel) or _junk_release(rel):
                continue
            guid = str(rel.get("guid") or "")
            if not guid or guid in seen_guids or rel.get("indexerId") is None:
                continue
            quality = ((rel.get("quality") or {}).get("quality")) or {}
            rel_res = _swap_resolution_rank(
                quality.get("resolution") or rel.get("qualityName") or rel.get("title"))
            codec_text = " ".join([str(rel.get("videoCodec") or ""), str(rel.get("title") or "")]).lower()
            codec = model.codec_family(rel.get("videoCodec") or rel.get("title"))
            if re.search(r"(?:^|[^a-z0-9])av1(?:[^a-z0-9]|$)", codec_text):
                codec = "AV1"
            elif re.search(r"(?:x265|h[ ._-]?265|hevc)", codec_text):
                codec = "HEVC"
            elif re.search(r"(?:x264|h[ ._-]?264|avc)", codec_text):
                codec = "H.264"
            row = {
                "guid": guid,
                "indexer_id": rel.get("indexerId"),
                "indexer": rel.get("indexer") or "",
                "title": rel.get("title") or "",
                "bytes": size,
                "saved_bytes": max(0, base_bytes - size),
                "codec": codec if codec != "Other" else (rel.get("videoCodec") or ""),
                "resolution": model.resolution_label(quality.get("resolution")) or "",
                "seeders": int(rel.get("seeders") or 0),
                "quality": quality.get("name") or "",
                "custom_format_score": int(rel.get("customFormatScore") or 0),
            }
            if is_season:
                row["full_season"] = True
            reasons: List[str] = []
            if efficient and not swap and not _codec_ok(rel, True):
                reasons.append("Non-HEVC copy")
            if base_res and rel_res and rel_res != base_res:
                reasons.append("Different resolution")
            if hdr and not _release_hdr(rel):
                reasons.append("SDR (original is HDR)")
            if _release_language_problem(rel):
                reasons.append("Language mismatch")
            prob = _auto_swap_problem(row, runtime_min=runtime_min, efficient=efficient, swap=swap)
            if prob and prob not in reasons and prob != "No HEVC or AV1 release at the same resolution":
                reasons.append(prob.replace("Only ", "").replace(" available", ""))
            if base_bytes and size > base_bytes * (1.0 - MIN_SAVE_RATIO):
                reasons.append("Modest saving")
            _add(row, reasons[0] if reasons else "Skipped by auto-swap")
            if len(extras) >= limit:
                break
    return extras


def _search(cfg: Config, item_id: str, efficient: bool, swap: bool, diag: Dict,
            manual: bool = False) -> Dict[str, Any]:
    entry = _entry(item_id)
    if str(item_id).startswith("plex-"):
        return {
            "id": item_id,
            "title": entry.get("title"),
            "plex_only": True,
            "can_add": bool(_tmdb_id(entry)),
            "message": "Not in Radarr. Add this film to Radarr, then search again.",
            "releases": [],
        }
    current = int(entry.get("bytes") or 0)
    current_res = _resolution_rank(entry.get("quality") or entry.get("_resolution"))
    target = _target_save(entry, swap)
    basis = _swap_basis(item_id) if swap else None
    expected = int((basis or {}).get("typical_bytes") or 0) or None
    hdr = bool((basis or {}).get("hdr"))
    if swap and basis:
        current = int(basis.get("bytes") or current)
        if basis.get("resolution") and basis.get("resolution") != "Mixed":
            current_res = _swap_resolution_rank(basis.get("resolution")) or current_res
        if basis.get("savings_bytes"):
            target = int(basis["savings_bytes"])
    if library.source_of(cfg) != "live":
        releases = _fixture_releases(
            current, efficient, target, expected, swap, hdr,
            (basis or {}).get("resolution") or "")
        for rel in releases:
            rel.setdefault("warning", "")
        payload = {
            "id": item_id, "title": entry.get("title"), "releases": releases,
            "plex_only": False, "current_bytes": current, "target_save": target,
            "current_quality": str(entry.get("quality") or ""),
        }
        if swap and not releases:
            payload["message"] = "No smaller release found"
        return payload
    diag["hdr"] = hdr
    try:
        found = _live_candidates(
            cfg, entry, current, current_res, efficient, target, expected, hdr, swap, basis,
            manual=manual)
    except ServiceError as exc:
        service = diag["service"]
        if exc.status == 404:
            return {
                "id": item_id, "title": entry.get("title"), "releases": [],
                "plex_only": False, "current_bytes": current, "target_save": target,
                "message": "Not in " + service,
            }
        if _is_timeout(exc):
            if manual:
                raise ReplaceError(
                    f"{service} search timed out after {MANUAL_SEARCH_TIMEOUT}s. Try again.", 504) from None
            raise ReplaceError(service + " search timed out. Try again.", 504) from None
        raise ReplaceError(service + " search failed: " + str(exc), 502) from None
    runtime_min = int(entry.get("_runtime_min") or 0)
    short_warns = {
        "Only low-bitrate releases available": "Low bitrate",
        "Only micro-encode releases available": "Micro-encode",
        "Only low-quality releases available": "Low quality",
    }
    ranked = _rank(found, runtime_min)[:12]
    for rel in ranked:
        w = _auto_swap_problem(rel, runtime_min=runtime_min, efficient=efficient, swap=swap)
        rel["warning"] = short_warns.get(w, w)
    payload = {
        "id": item_id,
        "title": entry.get("title"),
        "releases": ranked,
        "plex_only": False,
        "current_bytes": current,
        "target_save": target,
        "runtime_min": runtime_min,
        "current_quality": str(entry.get("quality") or ""),
    }
    if not payload["releases"] and efficient and not swap and str(item_id).startswith("movie-") and diag["fallback"]:
        fbs = _rank(diag["fallback"], runtime_min)[:12]
        for rel in fbs:
            w = _auto_swap_problem(rel, runtime_min=runtime_min, efficient=efficient, swap=swap) or "Non-HEVC copy"
            rel["warning"] = short_warns.get(w, w)
        payload["releases"] = fbs
        payload["message"] = "No HEVC or AV1 release at the same resolution. A smaller copy in another format is available."
    if manual and len(payload["releases"]) < 15:
        seen = {str(r.get("guid") or "") for r in payload["releases"] if r.get("guid")}
        extras = _manual_release_extras(
            diag, current, current_res, efficient, hdr, swap, runtime_min, seen,
            limit=max(0, 15 - len(payload["releases"])), item_id=item_id)
        if extras:
            payload["releases"] = (payload["releases"] + extras)[:15]
            if not payload.get("message") and not ranked:
                payload["message"] = "No release passed automatic quality checks. Review warnings before grabbing manually."
    if not payload["releases"]:
        payload["message"] = _no_release_reason(diag, efficient, swap)
        if not any(raw for raw, _c, _r in diag["groups"]) and str(item_id).startswith("movie-"):
            try:
                movie = Radarr(cfg.radarr_url, cfg.radarr_api_key, timeout=15).movie(
                    int(str(item_id).split("-", 1)[1]))
                if not movie:
                    payload["message"] = "Not in Radarr"
                elif movie.get("isAvailable") is False or movie.get("status") in ("announced", "inCinemas", "tba"):
                    status = str(movie.get("status") or "")
                    if status == "inCinemas":
                        payload["message"] = "No releases from indexers — film is only in cinemas according to Radarr"
                    elif status in ("announced", "tba"):
                        payload["message"] = "Film not released yet according to Radarr — no releases from indexers"
                    else:
                        payload["message"] = "Film is not yet available in Radarr — no releases from indexers"
            except ServiceError as exc:
                if exc.status == 404:
                    payload["message"] = "Not in Radarr"
                elif _is_timeout(exc):
                    payload["message"] = "No releases from indexers; checking film availability in Radarr timed out"
    return payload


# Radarr and Sonarr reject these because they do not consider the release an
# upgrade. Headroom deliberately replaces such files and handles the import
# after the new download is on disk. Keep every other rejection.
_UPGRADE_REJECTION = re.compile(
    r"^(?:"
    r"existing file meets cutoff\b"
    r"|existing (?:movie |episode )?file(?: on disk)? and (?:the )?(?:quality|language) profile\b.*?\bdoes not allow upgrades\b"
    r"|existing (?:movie |episode )?file(?: on disk)? is of equal or higher (?:preference|quality)\b"
    r"|not an upgrade for existing (?:movie |episode )?file\b"
    r")",
    re.IGNORECASE,
)


def _blocking_rejections(release: Dict) -> List[str]:
    if not release.get("rejected"):
        return []
    reasons = release.get("rejections") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    reasons = [str(r.get("reason") or r) if isinstance(r, dict) else str(r) for r in reasons]
    if not reasons:
        return ["Rejected without a stated reason"]
    return [r for r in reasons if not _UPGRADE_REJECTION.search(r.strip())]


def _record(raw: List[Dict], current: int, current_res: int) -> List[Dict]:
    diag = _DIAG.get()
    if diag is not None:
        diag["groups"].append((raw, current, current_res))
    return raw


_LANGUAGES = {
    "english": ("english", "eng"),
    "french": ("french", "fra", "fre", "francais", "français", "truefrench", "vf", "vff", "vfq", "vfi", "vf2"),
    "german": ("german", "ger", "deu", "deutsch"),
    "italian": ("italian", "ita", "italiano"),
    "spanish": ("spanish", "espanol", "español", "castellano", "latino"),
    "portuguese": ("portuguese", "pt-br", "dublado"),
    "russian": ("russian", "rus"),
    "japanese": ("japanese", "jpn"),
    "korean": ("korean", "kor"),
    "chinese": ("chinese", "chi", "zho", "mandarin", "cantonese"),
    "hindi": ("hindi",),
    "dutch": ("dutch", "nld"),
    "polish": ("polish", "lektor"),
    "swedish": ("swedish", "swe"),
    "norwegian": ("norwegian",),
    "danish": ("danish",),
    "finnish": ("finnish",),
    "turkish": ("turkish", "tur"),
    "czech": ("czech", "cze"),
    "hungarian": ("hungarian", "hun"),
    "arabic": ("arabic", "ara"),
    "thai": ("thai",),
    "nordic": ("nordic", "nordics"),
    "ukrainian": ("ukrainian", "ukr"),
    "romanian": ("romanian",),
    "greek": ("greek",),
    "tamil": ("tamil",),
    "telugu": ("telugu",),
}
_LANGUAGE_CONTEXT: ContextVar = ContextVar("headroom_release_languages", default=None)

_SITE_TLD = r"(?:com|org|net|to|tv|me|mx|cc|info|io|se|co|ws|biz|in|xyz|gg|bz|lt|su|ru|pw|sx|st|ag|sh|pro|club|site|top)"
_SITE_PREFIX = re.compile(
    r"^\s*(?:"
    r"[\[(]?(?:www\.|https?://)[a-z0-9-]+(?:\.[a-z0-9-]+)*\." + _SITE_TLD + r"(?![a-z0-9])[\])]?"
    r"|www\."
    r"|[\[][^\]]+[\]]"
    r"|\([a-z0-9][a-z0-9-]*\." + _SITE_TLD + r"\)"
    r"|[a-z0-9][a-z0-9-]*\.(?:com|org|net|info|biz|xyz|mx|cc|ws|gg|bz|lt)(?=\s*[-–—:|_]|\s+)"
    r"|[a-z0-9][a-z0-9-]*\.(?:to|tv|me|io|se|co|in)(?=\s*[-–—:|_])"
    r"|(?:yts|yify|rarbg|ettv|eztv|tgx|torrentgalaxy|1337x|limetorrents|uindex|scenetime)(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_REPUTABLE_GROUPS = {
    "ntb", "flux", "cmrg", "framestor", "qxr", "tigole", "sparks",
    "geckos", "hallowed", "kitsune", "d3g", "playweb", "successfulcrab", "tayto",
    "alsa", "bhdstudio", "ctrlhd", "don", "hifi", "lol", "rartv", "cakes", "trollhd",
    "taoe", "sartre", "neonoir", "saon", "vyndros", "silence", "byndr",
}
_MICRO_GROUPS = {
    "yts", "yts.mx", "yts.gg", "yts.bz", "yts.lt", "yify", "psa", "megusta", "ion10",
    "rarbg", "tgx", "rapta", "lama", "bone", "pahe", "galaxyrg", "galaxytv", "ettv", "eztv",
    "rmteam", "zero00", "v3sp4ev3r", "pgw", "1xbet", "joy",
}
_MIN_HEALTHY_MBPS = {2160: 8.0, 1080: 2.5, 720: 1.4, 480: 0.8}
_GOOD_AUDIO_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:"
    r"atmos|truehd|flac"
    r"|dts(?:[- .]?hd)?(?:[- .]?ma)?"
    r"|(?:ddp|dd\+|e[- .]?ac[- .]?3|ac[- .]?3)(?:[- .]?[1-7][. _]?[01])?"
    r"|dd[- .]?[257][. _]?[01]"
    r")(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_TEN_BIT_RE = re.compile(r"(?:^|[^a-z0-9])(?:10[- .]?bits?|hi10p?|main10)(?:[^a-z0-9]|$)", re.IGNORECASE)
_JUNK_RELEASE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:"
    r"cam|hdcam|camrip|ts|hdts|telesync|telecine|workprint|wp|screener|dvdscr|bdscr|predvd|r5"
    r"|line[- .]?audio|mic[- .]?audio|clean[- .]?audio|md[- .]?audio"
    r"|korsub|hardcoded|hc[- .]?subs?|1xbet"
    r"|rifeai|60fps|30fps|ai[- .]?upscale|anaglyph"
    r")(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_VIDEO_EXT_RE = re.compile(r"\.(?:mkv|mp4|avi|m4v|mov)$", re.IGNORECASE)
_GROUP_TAIL_RE = re.compile(r"-([a-z0-9.]+)(?:\s*\[[^\]]+\])*$", re.IGNORECASE)


def _language_name(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or ""
    name = str(value or "").strip().lower()
    if name in ("portuguese (brazil)", "portuguese (portugal)"):
        return "portuguese"
    return name


def _set_language_context(entry: Dict, metadata: Optional[Dict], client: Any) -> None:
    metadata = metadata or {}
    original = _language_name(metadata.get("originalLanguage") or entry.get("original_language")) or "english"
    allowed = {original}
    profile_id = metadata.get("qualityProfileId")
    try:
        profiles = client.quality_profiles() if hasattr(client, "quality_profiles") else []
        for profile in profiles or []:
            if profile_id is not None and profile.get("id") == profile_id:
                name = _language_name(profile.get("language"))
                if name == "original":
                    allowed.add(original)
                elif name and name not in ("any", "unknown"):
                    allowed.add(name)
                break
        language_id = metadata.get("languageProfileId")
        if language_id and hasattr(client, "language_profiles"):
            for profile in client.language_profiles() or []:
                if profile.get("id") == language_id:
                    for item in profile.get("languages") or []:
                        if item.get("allowed"):
                            name = _language_name(item.get("language"))
                            if name == "original":
                                allowed.add(original)
                            elif name and name not in ("any", "unknown"):
                                allowed.add(name)
                    break
    except ServiceError:
        # The original language remains a safe default.
        pass
    _LANGUAGE_CONTEXT.set((allowed, str(metadata.get("title") or entry.get("title") or "")))


def _release_language_problem(release: Dict) -> str:
    context = _LANGUAGE_CONTEXT.get() or ({"english"}, "")
    allowed, title = context
    text = str(release.get("title") or "").lower()
    text = _SITE_PREFIX.sub(" ", text)
    normalized_title = " ".join(re.findall(r"\w+", title.lower().replace("_", " ")))
    normalized = " ".join(re.findall(r"\w+", text.replace("_", " ")))
    if normalized_title:
        normalized = re.sub(r"(?<!\w)" + re.escape(normalized_title) + r"(?!\w)", " ", normalized, count=1)

    # Subtitle labels do not describe the audio track.
    aliases = sorted({token for tokens in _LANGUAGES.values() for token in tokens}, key=len, reverse=True)
    alias_pattern = "|".join(re.escape(token) for token in aliases)
    normalized = re.sub(
        r"(?<!\w)(?:" + alias_pattern + r")\s+(?:subs?|subtitles?|subbed)(?!\w)",
        " ", normalized)
    # MULTI-SUBS and SUBBED indicate subtitles only.
    normalized = re.sub(r"(?<!\w)(?:multi|dual)\s*(?:subs?|subtitles?)(?!\w)", " ", normalized)

    words = set(normalized.split())
    tagged = set()
    for lang, tokens in _LANGUAGES.items():
        for token in tokens:
            parts = set(re.findall(r"\w+", token))
            if parts and parts <= words:
                tagged.add(lang)
                break

    metadata = release.get("languages")
    if not isinstance(metadata, list):
        metadata = [release.get("language")] if release.get("language") else []
    listed = {_language_name(v) for v in metadata}
    listed -= {"", "unknown", "any"}

    multi = bool(words & {"multi", "dual", "dualaudio"})
    dubbed = bool(words & {"dubbed", "dub", "dublado", "dublagem"})

    if "nordic" in tagged and not (tagged & allowed):
        # NORDiC releases are packaged for Scandinavian audio or subtitles.
        return "Language does not match"
    if tagged:
        if tagged & allowed:
            return ""
        # The manager explicitly identified an additional audio track.
        # A single default language from Radarr is not enough to override a tag.
        if multi and listed & allowed and len(listed) > 1:
            return ""
        return "Language does not match"
    if multi or dubbed:
        # Require explicit confirmation for generic multi-language or dubbed names.
        if multi and listed & allowed and len(listed) > 1:
            return ""
        return "Language does not match"
    if listed and not (listed & allowed):
        return "Language does not match"
    return ""


def _site_prefixed(row: Dict) -> bool:
    return bool(_SITE_PREFIX.search(str(row.get("title") or "")))


def _release_group(title: str) -> str:
    clean = _VIDEO_EXT_RE.sub("", str(title or "").strip()).strip()
    low = clean.lower()
    if re.search(r"(?:^|[^a-z0-9])yts(?:\.[a-z]+)?(?:[^a-z0-9]|$)|yify", low):
        return "yts"
    match_group = _GROUP_TAIL_RE.search(clean)
    if match_group:
        return match_group.group(1).lower()
    tail_micro = re.search(
        r"[-.\s\[](psa|rapta|megusta|lama|bone|pahe|rmteam|zero00|joy|pgw|1xbet)(?:[\]\s-]*)$",
        low,
    )
    return tail_micro.group(1) if tail_micro else ""


def _junk_release(release: Dict) -> bool:
    qname = str((((release.get("quality") or {}).get("quality")) or {}).get("name") or "").strip().lower()
    if qname in ("workprint", "cam", "telesync", "telecine", "dvdscr", "regional"):
        return True
    title = str(release.get("title") or "")
    context = _LANGUAGE_CONTEXT.get() or (set(), "")
    media_title = str(context[1] or "").strip()
    check = title
    if media_title:
        pat = r"\W+".join(re.escape(tok) for tok in re.findall(r"\w+", media_title))
        if pat:
            check = re.sub(pat, " ", check, count=1, flags=re.IGNORECASE)
    return bool(_JUNK_RELEASE_RE.search(check))


def _file_is_hdr(file_obj: Optional[Dict]) -> bool:
    if not isinstance(file_obj, dict):
        return False
    media = file_obj.get("mediaInfo") or {}
    for key in ("videoDynamicRange", "videoDynamicRangeType"):
        val = str(media.get(key) or "").strip().upper()
        if val and val != "SDR":
            return True
    path = str(file_obj.get("relativePath") or file_obj.get("path") or "").upper()
    return bool(re.search(r"(?:^|[^A-Z0-9])(?:HDR10\+?|HDR|DV|DOVI|DOLBY[ ._-]?VISION)(?:[^A-Z0-9]|$)", path))


def _source_tier(row: Dict) -> int:
    text = " ".join([str(row.get("quality") or ""), str(row.get("title") or "")]).lower()
    if any(tok in text for tok in ("remux", "bluray", "blu-ray", "bdrip", "brrip", "web-dl", "webdl")):
        return 0
    if "webrip" in text or "web rip" in text:
        return 1
    return 2


def _audio_tier(row: Dict) -> int:
    title = str(row.get("title") or "")
    low = title.lower()
    if _GOOD_AUDIO_RE.search(title):
        return 0
    if re.search(r"(?:^|[^a-z0-9])6ch(?:[^a-z0-9]|$)", low) and "aac" not in low:
        return 0
    return 1


def _bitrate_starved(row: Dict, runtime_min: int) -> int:
    if runtime_min <= 0:
        return 0
    res = _swap_resolution_rank(row.get("resolution") or row.get("quality") or row.get("title"))
    floor = _MIN_HEALTHY_MBPS.get(res)
    size = int(row.get("bytes") or 0)
    if not floor or size <= 0:
        return 0
    mbps = (size * 8) / (runtime_min * 60 * 1_000_000)
    return 1 if mbps < floor else 0


def _release_preference(row: Dict, runtime_min: int = 0) -> tuple:
    title = str(row.get("title") or "")
    group = _release_group(title)
    micro = 1 if group in _MICRO_GROUPS else 0
    reputable = 0 if group in _REPUTABLE_GROUPS else 1
    cf_score = int(row.get("custom_format_score") or 0)
    cf_neg = 1 if cf_score < 0 else 0
    bit10 = 0 if _TEN_BIT_RE.search(title) else 1
    return (
        1 if _site_prefixed(row) else 0,
        cf_neg,
        _bitrate_starved(row, runtime_min),
        micro,
        _source_tier(row),
        _audio_tier(row),
        reputable,
        bit10,
        -cf_score,
    )


def _auto_swap_problem(row: Dict, runtime_min: int = 0, efficient: bool = False, swap: bool = False) -> str:
    """Return a non-empty reason if an automated swap should refuse this candidate."""
    if efficient and not swap and row.get("fallback"):
        return "No HEVC or AV1 release at the same resolution"
    episodes = row.get("episodes") if isinstance(row.get("episodes"), list) else None
    if episodes:
        for ep in episodes:
            problem = _auto_swap_problem(
                ep, runtime_min=int(ep.get("_runtime_min") or 0), efficient=efficient, swap=swap)
            if problem:
                return problem
        return ""
    if int(row.get("custom_format_score") or 0) < 0:
        return "Only low-quality releases available"
    if _release_group(row.get("title") or "") in _MICRO_GROUPS:
        return "Only micro-encode releases available"
    if _bitrate_starved(row, runtime_min):
        return "Only low-bitrate releases available"
    return ""


def _accept(release: Dict, current: int, current_res: int, efficient: bool,
            target: Optional[int], expected: Optional[int] = None, hdr: bool = False,
            swap: bool = False, allow_upgrade_res: bool = False) -> Optional[Dict]:
    if _blocking_rejections(release) or _release_language_problem(release) or _junk_release(release):
        return None
    stall_context = _STALL_SEARCH.get()
    if stall_context:
        from . import stalls
        if stalls.excluded(release, stall_context):
            return None
    if efficient and not swap:
        diag = _DIAG.get()
        actual_res = _swap_resolution_rank(
            (((release.get("quality") or {}).get("quality")) or {}).get("resolution")
            or release.get("qualityName") or release.get("title"))
        if not _res_matches(actual_res, current_res, allow_upgrade_res):
            return None
        if not _codec_ok(release, True):
            # Keep a substantially smaller copy as a last resort, clearly marked.
            if diag is not None and not allow_upgrade_res:
                fallback = _candidate(release, current, current_res, None, None, hdr, False)
                if fallback and fallback.get("guid") and fallback.get("indexer_id") is not None:
                    fallback["fallback"] = True
                    diag["fallback"].append(fallback)
            return None
        modern = _candidate(release, current, current_res, 1, None, hdr, False, allow_upgrade_res=allow_upgrade_res)
        if modern and modern.get("guid") and modern.get("indexer_id") is not None:
            return modern
        return None
    row = _candidate(release, current, current_res, target, expected, hdr, swap, allow_upgrade_res=allow_upgrade_res)
    if row and row.get("guid") and row.get("indexer_id") is not None:
        return row
    return None


def _accept_releases(raw: List[Dict], current: int, current_res: int, efficient: bool,
                     target: Optional[int], expected: Optional[int] = None, hdr: bool = False,
                     swap: bool = False, upgrade_expected: Optional[int] = None) -> List[Dict]:
    found = [row for row in (
        _accept(item, current, current_res, efficient, target, expected, hdr, swap, allow_upgrade_res=False)
        for item in raw
    ) if row]
    if found or not (swap or efficient) or not (0 < current_res < 1080):
        return found
    exp = upgrade_expected if swap else expected
    return [row for row in (
        _accept(item, current, current_res, efficient, target, exp, hdr, swap, allow_upgrade_res=True)
        for item in raw
    ) if row]


def _swap_basis(item_id: str) -> Optional[Dict]:
    view = model._RUNTIME.get("view") or {}
    rows = view.get("oversized")
    if not rows and model._RUNTIME.get("payloads") is not None:
        rows = model.build_oversized()
    elif not rows and not model._RUNTIME.get("live"):
        rows = model.build_oversized()
    for row in rows or []:
        if row.get("id") == item_id:
            return row
    return None


def _season_no(row: Dict) -> Optional[int]:
    val = row.get("seasonNumber")
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


_SWAP_LOCKS_MASTER = threading.Lock()
_SWAP_LOCKS: Dict[str, threading.Lock] = {}
_QUEUE_LOCK = threading.Lock()
_UPGRADE_REJECTION_WORDS = ("upgrade", "existing", "equal", "cutoff", "already exists", "not an upgrade")


def _swap_lock(item_id: str) -> threading.Lock:
    with _SWAP_LOCKS_MASTER:
        lock = _SWAP_LOCKS.get(item_id)
        if lock is None:
            lock = threading.Lock()
            _SWAP_LOCKS[item_id] = lock
        return lock


def _live_candidates(cfg: Config, entry: Dict, current: int, current_res: int,
                     efficient: bool, target: Optional[int], expected: Optional[int] = None,
                     hdr: bool = False, swap: bool = False, basis: Optional[Dict] = None,
                     manual: bool = False) -> List[Dict]:
    item_id = str(entry.get("id") or "")
    if item_id.startswith("movie-"):
        radarr = Radarr(
            cfg.radarr_url, cfg.radarr_api_key,
            timeout=_remaining_search_timeout(RELEASE_SEARCH_TIMEOUT, "Radarr"))
        raw = _record(radarr.releases(int(item_id.split("-", 1)[1])), current, current_res)
        metadata = {}
        if raw:
            try:
                metadata = radarr.movie(int(item_id.split("-", 1)[1]))
            except ServiceError as exc:
                if _is_timeout(exc):
                    raise
                metadata = {}
        _set_language_context(entry, metadata, radarr)
        if not hdr and _file_is_hdr(metadata.get("movieFile")):
            hdr = True
        upgrade_expected = None
        if swap and expected:
            runtime = int(entry.get("_runtime_min") or 0)
            upgrade_expected = max(expected, model.oversized_expected("movie", runtime, "1080p") if runtime else 0) or None
        return _accept_releases(
            raw, current, current_res, efficient, target, expected, hdr, swap,
            upgrade_expected=upgrade_expected)
    if not item_id.startswith("season-"):
        raise ReplaceError("This item cannot be replaced.")
    _prefix, series_id, season = item_id.split("-")
    sonarr = Sonarr(
        cfg.sonarr_url, cfg.sonarr_api_key,
        timeout=_remaining_search_timeout(RELEASE_SEARCH_TIMEOUT, "Sonarr"))
    metadata = {}
    if hasattr(sonarr, "series_one"):
        try:
            metadata = sonarr.series_one(int(series_id))
        except ServiceError as exc:
            if _is_timeout(exc):
                raise
    _set_language_context(entry, metadata, sonarr)
    partial = bool((basis or {}).get("partial_season"))
    stall_context = _STALL_SEARCH.get()
    if stall_context and stall_context.get("episode_id") is not None:
        partial = True
    if not partial:
        sonarr.timeout = _remaining_search_timeout(RELEASE_SEARCH_TIMEOUT, "Sonarr")
        raw_packs = sonarr.releases(series_id=int(series_id), season_number=int(season))
        # Reject single-episode releases even when fullSeason is omitted.
        season_packs = [item for item in (raw_packs or []) if _is_season_pack(item)]
        packs = _record(season_packs, current, current_res)
        upgrade_expected = None
        if swap and expected:
            runtime = int(entry.get("_runtime_min") or 0)
            upgrade_expected = max(expected, model.oversized_expected("tv", runtime, "1080p") if runtime else 0) or None
        found = _accept_releases(
            packs, current, current_res, efficient, target, expected, hdr, swap,
            upgrade_expected=upgrade_expected)
        if found:
            for row in found:
                row["full_season"] = True
            return found
        # Interactive manual swap already has season-pack results to show with warnings;
        # avoid spending the rest of the 55s HTTP budget looping per episode.
        if manual and season_packs:
            return []
    return _episode_bundle(
        sonarr, int(series_id), int(season), current, current_res, efficient, target, expected, hdr, swap, basis,
        manual=manual)


_SINGLE_EP_RE = re.compile(r"S\d{1,2}E\d{1,3}(?!-?E\d)", re.I)


def _is_season_pack(item: Dict) -> bool:
    if not isinstance(item, dict):
        return False
    full_flag = item.get("fullSeason")
    if full_flag is True:
        return True
    if full_flag is False:
        return False
    if item.get("episodeNumber") or item.get("episodeId"):
        return False
    eps = item.get("episodes")
    if isinstance(eps, list) and len(eps) == 1:
        return False
    title = str(item.get("title") or "")
    if _SINGLE_EP_RE.search(title):
        return False
    return True


def _episode_expected(episode: Dict) -> Optional[int]:
    info = episode.get("episodeFile") or {}
    media = info.get("mediaInfo") or {}
    quality = ((info.get("quality") or {}).get("quality")) or {}
    runtime = model.oversized_runtime_min(media.get("runTime"), episode.get("runtime"))
    resolution = model.oversized_resolution(
        quality.get("resolution"), None, None, info.get("path") or "")
    expected = model.oversized_expected("tv", runtime, resolution)
    return expected or None


def _episode_bundle(sonarr: Sonarr, series_id: int, season: int, current: int, current_res: int,
                    efficient: bool, target: Optional[int], expected: Optional[int] = None,
                    hdr: bool = False, swap: bool = False, basis: Optional[Dict] = None,
                    manual: bool = False) -> List[Dict]:
    wanted = {match.norm_path(path) for path in (basis or {}).get("flagged_paths") or [] if path}
    sonarr.timeout = _remaining_search_timeout(RELEASE_SEARCH_TIMEOUT, "Sonarr")
    raw_episodes = attach_episode_files(
        sonarr, series_id, sonarr.episodes(series_id, include_file=True))
    episodes = [
        ep for ep in raw_episodes
        if _season_no(ep) == season and ep.get("hasFile") and ep.get("id")
    ]
    stall_context = _STALL_SEARCH.get()
    if stall_context and stall_context.get("episode_id") is not None:
        episodes = [ep for ep in episodes
                    if int(ep["id"]) == int(stall_context["episode_id"])]
    elif wanted:
        episodes = [
            ep for ep in episodes
            if match.norm_path(((ep.get("episodeFile") or {}).get("path")) or "") in wanted
        ]
    if efficient and not swap and not stall_context:
        episodes = [
            ep for ep in episodes
            if model.codec_family(
                (((ep.get("episodeFile") or {}).get("mediaInfo")) or {}).get("videoCodec") or ""
            ) not in ("HEVC", "AV1")
        ]
    if not episodes:
        return []
    bundle_current = sum(int((ep.get("episodeFile") or {}).get("size") or 0) for ep in episodes) or current
    chosen = []

    def episode_search(episode):
        info = episode.get("episodeFile") or {}
        media = info.get("mediaInfo") or {}
        ep_runtime = model.oversized_runtime_min(media.get("runTime"), episode.get("runtime"))
        ep_hdr = bool(hdr or _file_is_hdr(info))
        file_bytes = int(info.get("size") or 0) or max(bundle_current // max(len(episodes), 1), 1)
        expected_file = _episode_expected(episode) if swap else None
        upgrade_expected_file = None
        if swap and expected_file:
            upgrade_expected_file = max(expected_file, model.oversized_expected("tv", ep_runtime, "1080p") if ep_runtime else 0) or None
        ep_id = int(episode["id"])
        ep_file_id = int(info["id"]) if info.get("id") is not None else None
        ep_timeout = _remaining_search_timeout(RELEASE_SEARCH_TIMEOUT, "Sonarr")
        ep_client = Sonarr(sonarr.base_url, sonarr.api_key, timeout=ep_timeout) if hasattr(sonarr, "base_url") and hasattr(sonarr, "api_key") else sonarr
        return ep_client.releases(episode_id=ep_id), file_bytes, expected_file, upgrade_expected_file, ep_runtime, ep_hdr, ep_id, ep_file_id

    # Sonarr can take more than a minute per episode. Search at most three
    # episodes at once, and stop if an episode has no suitable replacement.
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    for offset in range(0, len(episodes), 3):
        deadline = _SEARCH_DEADLINE.get()
        if deadline is not None and time.monotonic() >= deadline:
            if manual:
                raise ReplaceError(
                    f"Sonarr search timed out after {MANUAL_SEARCH_TIMEOUT}s. Try again.", 504)
            raise ReplaceError("The search took too long and was stopped. The current file was kept.", 504)
        batch = episodes[offset:offset + 3]
        if len(batch) == 1:
            results = [episode_search(batch[0])]
        else:
            pool = ThreadPoolExecutor(max_workers=len(batch))
            try:
                futures = [pool.submit(copy_context().run, episode_search, ep) for ep in batch]
                results = [future.result() for future in futures]
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        for raw, file_bytes, episode_expected, upgrade_expected_file, ep_runtime, ep_hdr, ep_id, ep_file_id in results:
            _record(raw, file_bytes, current_res)
            options = _accept_releases(
                raw, file_bytes, current_res, efficient, None, episode_expected, ep_hdr, swap,
                upgrade_expected=upgrade_expected_file)
            for row in options:
                row["episode_id"] = ep_id
                row["_runtime_min"] = ep_runtime
                if ep_file_id is not None:
                    row["episode_file_id"] = ep_file_id
            if not options:
                return []
            options.sort(key=lambda row: (_release_preference(row, ep_runtime), -int(row["saved_bytes"]),
                                          -int(row["seeders"])))
            selected = dict(options[0])
            selected["episode_id"] = ep_id
            chosen.append(selected)
    new_bytes = sum(int(row["bytes"]) for row in chosen)
    saved = bundle_current - new_bytes
    if saved <= 0:
        return []
    if swap:
        if new_bytes > int(bundle_current * 0.70):
            return []
        if expected and new_bytes > int(expected * 1.25):
            return []
    elif efficient and not swap:
        if new_bytes >= bundle_current:
            return []
    elif target is not None and saved < int(target):
        return []
    elif target is None and new_bytes > bundle_current * (1.0 - MIN_SAVE_RATIO):
        return []
    best = chosen[0]
    return [{
        "guid": "episodes:%s" % ",".join(str(row["guid"]) for row in chosen),
        "indexer_id": best.get("indexer_id"),
        "indexer": best.get("indexer") or "",
        "title": "Smaller episode releases",
        "bytes": new_bytes,
        "saved_bytes": saved,
        "codec": best.get("codec") or "",
        "resolution": best.get("resolution") or "",
        "seeders": min(int(row.get("seeders") or 0) for row in chosen),
        "quality": best.get("quality") or "",
        "episodes": chosen,
        "episode_ids": [row["episode_id"] for row in chosen if row.get("episode_id") is not None],
        "episode_file_ids": [row["episode_file_id"] for row in chosen if row.get("episode_file_id") is not None],
    }]


def _media_service_name(item_id: str) -> str:
    return "sonarr" if str(item_id).startswith(("season-", "show-")) else "radarr"


def _record_service(job: Dict[str, Any], service: str, status: str, detail: str,
                    ts: Optional[int] = None) -> None:
    services = job.get("services")
    if not isinstance(services, dict):
        services = {}
    else:
        services = dict(services)
    services[str(service)] = {
        "status": str(status),
        "detail": str(detail),
        "ts": int(ts if ts is not None else time.time()),
    }
    job["services"] = services


def grab(cfg: Config, store, item_id: str, guid: str, indexer_id: int,
         episodes: Optional[List[Dict]] = None,
         release: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    entry = _entry(item_id)
    if str(item_id).startswith("plex-"):
        raise ReplaceError("Add this film to Radarr before replacing it.")
    with _BG_LOCK:
        _CANCELLED.discard(str(item_id))
    current = int(entry.get("bytes") or 0)
    now = int(time.time())
    job: Dict[str, Any] = {
        "state": "grabbing",
        "title": entry.get("title"),
        "at": now,
        "started_at": now,
        "current_bytes": current,
        "original_quality": str(entry.get("quality") or ""),
        "original_codec": str(entry.get("codec") or ""),
        "original_path": str(entry.get("path") or ""),
        "original_year": int(entry.get("year") or 0),
        "plex_added_at": int(entry.get("added_ts") or 0),
        "guid": guid,
        "indexer_id": indexer_id,
    }
    if episodes:
        job["episode_ids"] = [int(r["episode_id"]) for r in episodes if r.get("episode_id") is not None]
        job["episode_file_ids"] = [int(r["episode_file_id"]) for r in episodes if r.get("episode_file_id") is not None]
    if isinstance(release, dict) and release:
        rel_title = str(release.get("title") or "").strip()
        job["manual"] = True
        job["background"] = True
        job["dismissed"] = False
        swap_mode = str(release.get("swap_mode") or "").strip().lower()
        if swap_mode in ("older", "oversized"):
            job["swap_mode"] = swap_mode
            job["efficient"] = (swap_mode == "older")
            job["swap"] = (swap_mode == "oversized")
        if rel_title:
            job["release_title"] = rel_title
            grp = _release_group(rel_title)
            if grp:
                job["release_group"] = str(grp)
        if release.get("bytes"):
            job["release_bytes"] = int(release["bytes"])
        if release.get("saved_bytes"):
            job["saved_bytes"] = int(release["saved_bytes"])
        for src_k, dst_k in (
            ("quality", "release_quality"),
            ("codec", "release_codec"),
            ("resolution", "release_resolution"),
            ("indexer", "release_indexer"),
        ):
            if release.get(src_k):
                job[dst_k] = str(release[src_k])
        if release.get("seeders") is not None:
            job["release_seeders"] = int(release["seeders"] or 0)
        if release.get("custom_format_score") is not None:
            job["release_cf_score"] = int(release["custom_format_score"] or 0)
    previous = dict((store.replace_jobs() if store is not None else {}).get(item_id) or {})
    if isinstance(release, dict) and release and "swap_mode" not in job:
        if "efficient" in previous:
            job["efficient"] = bool(previous["efficient"])
        if "swap" in previous:
            job["swap"] = bool(previous["swap"])
        if previous.get("swap_mode"):
            job["swap_mode"] = previous["swap_mode"]
    if previous.get("plex_added_at") and not job.get("plex_added_at"):
        job["plex_added_at"] = int(previous["plex_added_at"])
    if previous.get("original_year") and not job.get("original_year"):
        job["original_year"] = int(previous["original_year"])
    if previous.get("background") and not isinstance(release, dict):
        for key in (
            "background", "swap", "efficient", "swap_mode", "notified", "started_at",
            "saved_bytes", "release_bytes", "release_title",
            "release_quality", "release_codec", "release_resolution",
            "release_indexer", "release_group", "release_seeders", "release_cf_score",
            "original_quality", "original_codec", "original_path", "original_year",
            "plex_added_at", "services",
        ):
            if key in previous and previous[key] not in (None, ""):
                job[key] = dict(previous[key]) if key == "services" and isinstance(previous[key], dict) else previous[key]
        if previous.get("title"):
            job["title"] = previous["title"]
    if library.source_of(cfg) == "live":
        _capture_plex_added_at(cfg, item_id, job)
    if library.source_of(cfg) != "live":
        job["state"] = "grabbed"
        job["message"] = "Grabbed. The sample keeps the current file until a smaller version would be imported."
        if store is not None:
            store.save_replace_job(item_id, job)
        return {"ok": True, "pending": False, "fixture": True, "state": "grabbed",
                "message": job["message"]}
    media_svc = _media_service_name(item_id)
    grabbed_ep_ids: List[int] = []
    try:
        grabbed_ep_ids = _grab_release(cfg, item_id, guid, indexer_id, episodes)
    except ServiceError as exc:
        if store is not None:
            failed = dict(job)
            if grabbed_ep_ids:
                failed["grabbed_episode_ids"] = grabbed_ep_ids
            fail_ts = int(time.time())
            _record_service(failed, media_svc, "failed", "Grab rejected: %s" % exc, fail_ts)
            _record_service(failed, "plex", "unchanged", "Library file untouched", fail_ts)
            _record_service(failed, "headroom", "updated", "Recorded failure; original file kept", fail_ts)
            failed.update({"state": "failed",
                           "finished_at": fail_ts,
                           "message": "The grab failed, so the current file was left in place."})
            store.save_replace_job(item_id, failed)
        raise ReplaceError("The grab failed, so the current file was left in place. %s" % exc, 502) from None
    if grabbed_ep_ids:
        job["grabbed_episode_ids"] = grabbed_ep_ids
    grab_ts = int(time.time())
    _record_service(job, media_svc, "updated", "Grabbed replacement release", grab_ts)
    if getattr(cfg, "tr_enabled", False):
        _record_service(job, "transmission", "updated", "Sent to download client", grab_ts)
    if job.get("background"):
        grabbed_at = time.time()
        job.update(grabbed_at=grabbed_at, attempt=1)
        if episodes:
            job["episode_releases"] = [
                {"episode_id": row.get("episode_id"), "guid": row.get("guid"), "title": row.get("title")}
                for row in episodes
            ]
    job["state"] = "downloading"
    job["message"] = "Grabbed. The current file stays until the smaller version is imported."
    if store is not None:
        store.save_replace_job(item_id, job)
        _correct_missing_movie_message(cfg, store, item_id)
        if str(item_id).startswith("movie-"):
            job = dict((store.replace_jobs() or {}).get(item_id) or job)
        _start_finish(cfg, store, item_id)
    return {
        "ok": True,
        "pending": True,
        "state": "downloading",
        "message": job["message"],
    }


def _grab_release(cfg: Config, item_id: str, guid: str, indexer_id: int,
                  episodes: Optional[List[Dict]]) -> List[int]:
    if item_id.startswith("movie-"):
        Radarr(cfg.radarr_url, cfg.radarr_api_key).grab(guid, indexer_id)
        return []
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    if episodes:
        grabbed: List[int] = []
        for row in episodes:
            sonarr.grab(str(row.get("guid") or ""), int(row.get("indexer_id") or 0))
            if row.get("episode_id") is not None:
                grabbed.append(int(row["episode_id"]))
        return grabbed
    sonarr.grab(guid, indexer_id)
    return []


def _start_finish(cfg: Config, store, item_id: str) -> None:
    thread = threading.Thread(target=_finish_swap, args=(cfg, store, item_id), daemon=True)
    thread.start()


def _finish_swap(cfg: Config, store, item_id: str) -> None:
    for _ in range(40):
        time.sleep(3)
        try:
            if library.source_of(cfg) == "live":
                library.activate(cfg, store)
            if advance_swap(cfg, store, item_id):
                _finish_notice(cfg, store, item_id)
                return
        except Exception:
            return


def _advance_lock(store, item_id: str) -> threading.RLock:
    key = (str(getattr(store, "path", id(store))), str(item_id))
    with _ADVANCE_GUARD:
        return _ADVANCE_LOCKS.setdefault(key, threading.RLock())


def _serialized_swap(fn):
    @functools.wraps(fn)
    def wrapped(cfg, store, item_id):
        with _advance_lock(store, item_id):
            result = fn(cfg, store, item_id)
            _correct_missing_movie_message(cfg, store, item_id)
            return result
    return wrapped


_ADVANCE_GUARD = threading.Lock()
_ADVANCE_LOCKS = {}


def _match_queue_download(row: Dict, job: Dict) -> bool:
    """If the job recorded a guid/title/downloadId, match against it when possible."""
    dl_ids = {str(x).lower() for x in (job.get("download_ids") or []) if x}
    if job.get("download_id"):
        dl_ids.add(str(job["download_id"]).lower())
    if dl_ids:
        row_dl = str(row.get("downloadId") or "").lower()
        return bool(row_dl and row_dl in dl_ids)
    return True


@_serialized_swap
def advance_swap(cfg: Config, store, item_id: str) -> bool:
    """Move one swap forward. Serialized per item_id. Returns True when finished."""
    return _advance_swap_locked(cfg, store, item_id)


def _advance_swap_locked(cfg: Config, store, item_id: str) -> bool:
    jobs = store.replace_jobs() if store is not None else {}
    job = dict(jobs.get(item_id) or {})
    if swap_done(job) or job.get("state") in ("grabbed", "failed", "no_release", "cancelled"):
        return True
    if library.source_of(cfg) != "live":
        job["state"] = "grabbed"
        store.save_replace_job(item_id, job)
        return True
    if job.get("import_pending"):
        from . import safe_import
        try:
            result = safe_import.confirm(cfg, store, item_id, job)
        except ServiceError as exc:
            log.warning("Could not confirm manual import for %s: %s", item_id, exc)
            return False
        if result == "failed":
            return True
        if result == "waiting":
            return False
        if item_id.startswith("movie-") or not (
                job.get("season_imports") and (job.get("individual_episodes") or
                job.get("release_title") == "Smaller episode releases" or job.get("individual_import"))):
            now_bytes = _current_bytes(cfg, item_id)
            job.update(state="grabbed", message="Swapped", new_bytes=now_bytes)
            current = int(job.get("current_bytes") or 0)
            if current and now_bytes and now_bytes < current:
                job["saved_bytes"] = current - now_bytes
                job["message"] = "Swapped · saved %s" % _size_text(current - now_bytes)
            store.save_replace_job(item_id, job)
            library.invalidate()
            library.mark_dirty(store, "library")
            return True
        return _advance_episode_swap(cfg, store, item_id, job,
                                     int(job.get("current_bytes") or 0),
                                     _current_bytes(cfg, item_id))

    entry = None
    try:
        if model._RUNTIME.get("view") is None and model._RUNTIME.get("payloads") is None:
            _activate_library(cfg, store)
        entry = _entry(item_id)
    except ReplaceError:
        if _activate_library(cfg, store):
            try:
                entry = _entry(item_id)
            except ReplaceError:
                entry = None
    current = int(job.get("current_bytes") or (entry or {}).get("bytes") or 0)
    try:
        now_bytes = _current_bytes(cfg, item_id)
    except ServiceError as exc:
        if entry is None and exc.status == 404:
            job["state"] = "failed"
            job["message"] = MISSING_TITLE_MESSAGE
            store.save_replace_job(item_id, job)
            return True
        raise
    if job.get("background"):
        from . import stalls
        if stalls.check(cfg, store, item_id, job, current, now_bytes):
            return False
    if item_id.startswith("season-") and (job.get("season_imports") or job.get("individual_episodes") or
            (job.get("release_title") == "Smaller episode releases")):
        return _advance_episode_swap(cfg, store, item_id, job, current, now_bytes)
    if item_id.startswith("season-"):
        season_queue = _queue_rows(cfg, item_id)
        if len({_output_folder(row) for row in season_queue if _output_folder(row)}) > 1:
            return _advance_episode_swap(cfg, store, item_id, job, current, now_bytes)

    if entry is None:
        # The saved view can omit a title that Radarr or Sonarr still manages.
        # Continue following the existing download instead of abandoning it.
        entry = {"id": item_id, "title": job.get("title") or item_id,
                 "bytes": current, "kind": "season" if item_id.startswith("season-") else "movie"}
    if now_bytes and current and now_bytes < current:
        _complete_swap(job, now_bytes, item_id=item_id)
        store.save_replace_job(item_id, job)
        library.invalidate()
        library.mark_dirty(store, "library")
        _refresh_plex_after_swap(cfg, item_id, store=store)
        return True
    queued = _queue_rows(cfg, item_id)
    queued = [row for row in queued if _match_queue_download(row, job)]
    if any(str(row.get("trackedDownloadState") or "").lower() in ("importing", "imported") for row in queued):
        # Radarr or Sonarr is importing this download itself. Let it finish.
        job["state"] = "downloading"
        job["message"] = "Waiting for the smaller download to be imported. "
        job["message"] += "The current file stays until the replacement is imported."
        store.save_replace_job(item_id, job)
        return False
    if any(_queue_failed(row) for row in queued):
        job["state"] = "failed"
        job["finished_at"] = int(time.time())
        job["message"] = "The download failed. The current file was left in place."
        _record_service(job, _media_service_name(item_id), "failed", "Download failed in queue")
        _record_service(job, "plex", "unchanged", "Library file untouched")
        _record_service(job, "headroom", "updated", "Recorded failure; original file kept")
        store.save_replace_job(item_id, job)
        return True
    ready = [row for row in queued if _download_ready(row)]
    if not ready:
        job["state"] = "downloading"
        job["message"] = "Waiting for the smaller download. The current file is still here."
        store.save_replace_job(item_id, job)
        return False
    folder = _output_folder(ready[0])
    dl_id = str(ready[0].get("downloadId") or "")
    if not folder:
        return False
    try:
        imported = _import_replacement(cfg, item_id, folder, download_id=dl_id)
    except (ServiceError, ReplaceError) as exc:
        if isinstance(exc, ServiceError) and _import_race(exc):
            # The manager may have imported the download while we were asking
            # about it. Check again now and retry on a later poll.
            try:
                after = _current_bytes(cfg, item_id)
            except ServiceError:
                after = 0
            if after and current and after < current:
                _complete_swap(job, after, item_id=item_id)
                store.save_replace_job(item_id, job)
                library.invalidate()
                library.mark_dirty(store, "library")
                _refresh_plex_after_swap(cfg, item_id, store=store)
                return True
            attempts = int(job.get("import_retries") or 0) + 1
            job["import_retries"] = attempts
            if attempts <= 8:
                job["state"] = "downloading"
                job["message"] = "Waiting for the library to finish importing the smaller download."
                store.save_replace_job(item_id, job)
                return False
            job["message"] = "The replacement downloaded, but the import could not be confirmed. %s" % exc
            job["state"] = "failed"
            job["finished_at"] = int(time.time())
            _record_service(job, _media_service_name(item_id), "failed", "Import could not be confirmed: %s" % exc)
            _record_service(job, "plex", "unchanged", "Library file untouched")
            _record_service(job, "headroom", "updated", "Recorded failure; original file kept")
            store.save_replace_job(item_id, job)
            return True
        job["state"] = "failed"
        job["finished_at"] = int(time.time())
        job["message"] = "The replacement downloaded, but it could not be imported. The current file was left in place. %s" % exc
        _record_service(job, _media_service_name(item_id), "failed", "Import failed: %s" % exc)
        _record_service(job, "plex", "unchanged", "Library file untouched")
        _record_service(job, "headroom", "updated", "Recorded failure; original file kept")
        store.save_replace_job(item_id, job)
        return True
    if imported == "imported":
        try:
            latest = _current_bytes(cfg, item_id)
        except ServiceError:
            latest = 0
        _complete_swap(job, latest, item_id=item_id)
        store.save_replace_job(item_id, job)
        library.invalidate()
        library.mark_dirty(store, "library")
        _refresh_plex_after_swap(cfg, item_id, store=store)
        return True
    if imported != "needs_replace":
        job["state"] = "downloading"
        job["message"] = "The smaller download is ready. Waiting to import it. The current file is still here."
        store.save_replace_job(item_id, job)
        return False
    # The manager won't import this automatically because it is not an upgrade.
    # A manual import overrides that check. Keep the old file until confirmed.
    latest = _current_bytes(cfg, item_id)
    if latest and current and latest < current:
        _complete_swap(job, latest, item_id=item_id)
        store.save_replace_job(item_id, job)
        library.invalidate()
        library.mark_dirty(store, "library")
        _refresh_plex_after_swap(cfg, item_id, store=store)
        return True
    from . import safe_import
    try:
        imported = safe_import.start(cfg, store, item_id, job, folder)
    except (ServiceError, transmission.TransmissionError, ReplaceError) as exc:
        if job.get("import_pending") and isinstance(exc, ServiceError):
            log.warning("Manual import for %s will be checked again: %s", item_id, exc)
            store.save_replace_job(item_id, job)
            return False
        job["state"] = "failed"
        job["finished_at"] = int(time.time())
        job["message"] = "The replacement is downloaded, but the swap did not finish. %s" % exc
        _record_service(job, _media_service_name(item_id), "failed", "Swap import failed: %s" % exc)
        _record_service(job, "plex", "unchanged", "Library file untouched")
        _record_service(job, "headroom", "updated", "Recorded failure; original file kept")
        store.save_replace_job(item_id, job)
        return True
    if imported == "imported":
        latest = _current_bytes(cfg, item_id)
        _complete_swap(job, latest, item_id=item_id)
        store.save_replace_job(item_id, job)
        library.invalidate()
        library.mark_dirty(store, "library")
        _refresh_plex_after_swap(cfg, item_id, store=store)
        return True
    if imported == "failed":
        return True
    return False


def _advance_episode_swap(cfg: Config, store, item_id: str, job: Dict,
                          current: int, now_bytes: int) -> bool:
    """Import individual episode downloads without removing unrelated episodes."""
    queued = _queue_rows(cfg, item_id)
    done = list(job.get("season_imports") or [])
    failed = []
    pending = []
    seen = set()
    for row in queued:
        folder = _output_folder(row)
        if folder and folder in seen:
            continue
        if folder:
            seen.add(folder)
        if folder and folder in done:
            continue
        tracked = str(row.get("trackedDownloadState") or "").lower()
        if _queue_failed(row):
            failed.append(row)
            continue
        if tracked in ("importing", "imported") or not _download_ready(row) or not folder:
            pending.append(row)
            continue
        try:
            dl_id = str(row.get("downloadId") or "")
            result = _import_replacement(cfg, item_id, folder, download_id=dl_id)
            if result == "needs_replace":
                from . import safe_import
                job["individual_import"] = True
                result = safe_import.start(cfg, store, item_id, job, folder)
                if result in ("waiting", "failed"):
                    if result == "failed":
                        return True
                    pending.append(row)
                    store.save_replace_job(item_id, job)
                    if not job.get("import_pending"):
                        continue
                    return False
            if result == "imported":
                done.append(folder)
                job["season_imports"] = done
                store.save_replace_job(item_id, job)
            else:
                pending.append(row)
        except (ServiceError, transmission.TransmissionError, ReplaceError) as exc:
            if isinstance(exc, ServiceError) and _import_race(exc):
                attempts = int(job.get("import_retries") or 0) + 1
                job["import_retries"] = attempts
                if attempts <= 8:
                    pending.append(row)
                    continue
            job.update(state="failed", message="The replacement downloaded, but it could not be imported. %s" % exc,
                       season_imports=done)
            store.save_replace_job(item_id, job)
            return True
    if pending:
        job.update(state="downloading", message="Waiting for the smaller download. Each current episode stays until its replacement is ready.")
        if done:
            job["season_imports"] = done
        store.save_replace_job(item_id, job)
        return False
    if any(t.get("gave_up") for t in (job.get("downloads") or {}).values()):
        from . import stalls
        stalls.give_up(cfg, store, item_id, job)
        return True
    if failed:
        job.update(state="failed", finished_at=int(time.time()),
                   message="The download failed. The current file was left in place.")
        _record_service(job, _media_service_name(item_id), "failed", "Episode download failed in queue")
        _record_service(job, "plex", "unchanged", "Library file untouched")
        _record_service(job, "headroom", "updated", "Recorded failure; original file kept")
        store.save_replace_job(item_id, job)
        return True
    if done or (current and now_bytes and now_bytes < current):
        try:
            latest = _current_bytes(cfg, item_id)
        except ServiceError:
            latest = now_bytes
        _complete_swap(job, latest, item_id=item_id)
        store.save_replace_job(item_id, job)
        library.invalidate()
        library.mark_dirty(store, "library")
        _refresh_plex_after_swap(cfg, item_id, store=store)
        return True
    job.update(state="downloading", message="Waiting for the smaller download. The current file is still here.")
    store.save_replace_job(item_id, job)
    return False


def _current_bytes(cfg: Config, item_id: str) -> int:
    if item_id.startswith("movie-"):
        movie = Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(item_id.split("-", 1)[1]))
        if movie.get("hasFile") is False:
            return 0
        movie_file = movie.get("movieFile") or {}
        return int(movie_file.get("size") or movie.get("sizeOnDisk") or 0)
    if item_id.startswith("season-"):
        _prefix, series_id, season = item_id.split("-")
        total = 0
        for episode_file in Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).episode_files(int(series_id)):
            if _season_no(episode_file) == int(season):
                total += int(episode_file.get("size") or 0)
        return total
    return 0


def _queue_rows(cfg: Config, item_id: str) -> List[Dict]:
    rows = []
    if item_id.startswith("movie-") and cfg.radarr_url:
        movie_id = int(item_id.split("-", 1)[1])
        for row in Radarr(cfg.radarr_url, cfg.radarr_api_key).queue():
            if int(row.get("movieId") or 0) == movie_id:
                rows.append(row)
    elif item_id.startswith("season-") and cfg.sonarr_url:
        _prefix, series_id, season = item_id.split("-")
        sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
        episodes = None
        for row in sonarr.queue():
            if int(row.get("seriesId") or 0) != int(series_id):
                continue
            season_no = _season_no(row)
            # Sonarr v3 omits seasonNumber on individual episode downloads.
            if season_no is None and row.get("episodeId"):
                if episodes is None:
                    episodes = {int(ep["id"]): _season_no(ep)
                                for ep in sonarr.episodes(int(series_id)) if ep.get("id") is not None}
                season_no = episodes.get(int(row["episodeId"]))
            if season_no is not None and int(season_no) == int(season):
                rows.append(row)
    return rows


def _queue_failed(row: Dict) -> bool:
    status = str(row.get("status") or "").lower()
    tracked = str(row.get("trackedDownloadStatus") or "").lower()
    return status in ("failed",) or tracked == "error"


def _download_ready(row: Dict) -> bool:
    status = str(row.get("status") or "").lower()
    state = str(row.get("trackedDownloadState") or "").lower()
    sizeleft = row.get("sizeleft")
    if sizeleft is not None and int(sizeleft or 0) > 0:
        return False
    return status == "completed" or state in ("importpending", "importblocked")


def _output_folder(row: Dict) -> str:
    return str(row.get("outputPath") or row.get("downloadPath") or "")


def _is_upgrade_rejection(rejection: Any) -> bool:
    reason = str(rejection.get("reason") if isinstance(rejection, dict) else rejection or "").lower()
    return any(word in reason for word in _UPGRADE_REJECTION_WORDS)


def _rejection_needs_replace(rows: List[Dict]) -> bool:
    """Return True ONLY if at least one file has rejections and ALL rejections are upgrade/existing."""
    saw_rejection = False
    for row in rows:
        rejs = list(row.get("rejections") or [])
        if not rejs:
            continue
        saw_rejection = True
        if not all(_is_upgrade_rejection(rej) for rej in rejs):
            return False
    return saw_rejection


class _PreloadedSonarr:
    """Reuse the initial manual-import response when trying Sonarr fallbacks."""

    def __init__(self, sonarr, found):
        self._sonarr = sonarr
        self._found = found

    def manual_import(self, folder, series_id):
        return self._found or []

    def __getattr__(self, name):
        return getattr(self._sonarr, name)


MISSING_FILE_MESSAGE = "No current file; this download will restore it."


def _movie_file_missing(movie: Dict) -> bool:
    if not movie:
        return False
    if "hasFile" in movie:
        return movie.get("hasFile") is False
    return not movie.get("movieFile") and not int(movie.get("sizeOnDisk") or 0)


_CURRENT_FILE_PHRASES = (
    ("The current file is still here; trying again.", None),
    ("The current file is still here.", None),
    ("The current file stays until the replacement is imported.", None),
    ("The current file stays until the new file is confirmed.", None),
    ("The current file stays until the smaller version is imported.", None),
    ("The current file was left in place.", None),
    ("Headroom did not remove the current file.", None),
    ("The current file was kept.", None),
    ("Your current file was kept", None),
)


def _correct_missing_movie_message(cfg: Config, store, item_id: str) -> None:
    """Describe a movie swap accurately when Radarr has no current file."""
    if store is None or not str(item_id).startswith("movie-") or not getattr(cfg, "radarr_url", ""):
        return
    if library.source_of(cfg) != "live":
        return
    job = dict((store.replace_jobs() or {}).get(item_id) or {})
    message = str(job.get("message") or "")
    if not job or swap_done(job):
        return
    phrases = [a for a, _ in _CURRENT_FILE_PHRASES if a in message]
    if not phrases:
        return
    try:
        movie = Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(str(item_id).split("-", 1)[1]))
    except ServiceError:
        return
    if not _movie_file_missing(movie):
        return
    phrase = phrases[0]
    if job.get("state") == "failed":
        replacement = "There is still no current file."
    elif phrase.endswith("; trying again."):
        replacement = "Trying again. " + MISSING_FILE_MESSAGE
    else:
        replacement = MISSING_FILE_MESSAGE
    message = message.replace(phrase, replacement)
    job["message"] = message
    store.save_replace_job(item_id, job)


MISSING_TITLE_MESSAGE = "The title is no longer in the library. The current file was not removed by this swap."


def _activate_library(cfg: Config, store) -> bool:
    if store is None or library.source_of(cfg) != "live":
        return False
    try:
        library.activate(cfg, store)
        return True
    except library.LibraryError:
        return False


def _import_race(exc: ServiceError) -> bool:
    text = str(exc).lower()
    return any(token in text for token in (
        "file doesn't exist", "file does not exist", "could not find file",
        "could not find a part of the path", "directory not found",
    ))


def _download_imports(found: List[Dict], folder: str, library_folder: str = "") -> List[Dict]:
    """Use only files from the download, including its subfolders."""
    root = os.path.normpath(folder)
    out = []
    for row in found or []:
        path = str(row.get("path") or "")
        if not path:
            # Older responses may omit the path; preserve compatibility.
            out.append(row)
            continue
        path = os.path.normpath(path)
        inside = path == root or path.startswith(root.rstrip("/") + "/")
        if not inside:
            continue
        if library_folder:
            lib = os.path.normpath(library_folder)
            if path == lib or path.startswith(lib.rstrip("/") + "/"):
                # A manager download folder should not be the library itself.
                continue
        if os.path.exists(root) and not os.path.exists(path):
            continue
        out.append(row)
    if out and any(str(row.get("path") or "") for row in out):
        # Prefer the main video over samples and extras when several are returned.
        primary = [row for row in out if not re.search(
            r"(?:^|[._ -])(sample|trailer)(?:[._ -]|$)",
            os.path.basename(str(row.get("path") or "")), re.IGNORECASE)]
        if primary:
            out = primary
    return out


def _build_manual_import_payload(item_id: str, rows: List[Dict], download_id: str = "") -> List[Dict]:
    payload = []
    for row in rows:
        path = row.get("path") or ""
        if not path:
            continue
        if item_id.startswith("movie-"):
            movie_id = int(item_id.split("-", 1)[1])
            entry = {
                "path": path,
                "movieId": movie_id,
                "quality": row.get("quality") or {},
                "languages": row.get("languages") or [],
            }
        else:
            _prefix, series_id, _season = item_id.split("-")
            ep_ids = []
            for ep in row.get("episodes") or []:
                if isinstance(ep, dict) and ep.get("id") is not None:
                    ep_ids.append(int(ep["id"]))
            if not ep_ids and row.get("episodeIds"):
                ep_ids = [int(eid) for eid in row["episodeIds"]]
            entry = {
                "path": path,
                "seriesId": int(series_id),
                "episodeIds": ep_ids,
                "quality": row.get("quality") or {},
                "languages": row.get("languages") or [],
            }
        dl = download_id or row.get("downloadId") or ""
        if dl:
            entry["downloadId"] = str(dl)
        payload.append(entry)
    return payload


def _import_replacement(cfg: Config, item_id: str, folder: str,
                        download_id: str = "", episode_ids: Optional[set] = None) -> str:
    if item_id.startswith("movie-"):
        radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
        movie_id = int(item_id.split("-", 1)[1])
        found = radarr.manual_import(folder, movie_id)
        if found:
            movie = radarr.movie(movie_id)
            from . import safe_import
            raw_found, found = safe_import.movie_candidates(
                radarr, movie_id, folder, str(movie.get("path") or ""))
            if raw_found and not found:
                return "waiting"
        if not found:
            radarr.downloaded_movies_scan()
            return "waiting"
        if _rejection_needs_replace(found):
            return "needs_replace"
        if any(row.get("rejections") for row in found):
            raise ReplaceError("Radarr rejected the replacement.")
        payload = _build_manual_import_payload(item_id, found, download_id=download_id)
        if not payload:
            raise ReplaceError("Radarr returned no importable files.")
        radarr.manual_import_files(payload)
        return "imported"
    _prefix, series_id, _season = item_id.split("-")
    sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
    found = sonarr.manual_import(folder, int(series_id))
    raw_found = found
    if found:
        root = os.path.normpath(folder)
        filtered = []
        for row in found:
            path = str(row.get("path") or "")
            if path:
                path = os.path.normpath(path)
                if path != root and not path.startswith(root.rstrip("/") + "/"):
                    continue
            if episode_ids:
                row_eps = {int(ep["id"]) for ep in (row.get("episodes") or []) if isinstance(ep, dict) and ep.get("id") is not None}
                row_eps.update(int(eid) for eid in (row.get("episodeIds") or []))
                if row_eps and not (row_eps & episode_ids):
                    continue
            filtered.append(row)
        found = filtered
    if not found and hasattr(sonarr, "get"):
        from . import safe_import
        _, downloaded, fallback = safe_import.season_candidates(
            cfg, _PreloadedSonarr(sonarr, raw_found), item_id, folder)
        if fallback and downloaded:
            # Map and confirm these downloads through the same safe import path.
            return "needs_replace"
    if raw_found and not found:
        return "waiting"
    if not found:
        sonarr.downloaded_episodes_scan()
        return "waiting"
    if _rejection_needs_replace(found):
        return "needs_replace"
    if any(row.get("rejections") for row in found):
        raise ReplaceError("Sonarr rejected the replacement.")
    payload = _build_manual_import_payload(item_id, found, download_id=download_id)
    if not payload:
        raise ReplaceError("Sonarr returned no importable files.")
    sonarr.manual_import_files(payload)
    return "imported"


def _remove_current(cfg: Config, store, entry: Dict, folder: str = "",
                    episode_ids: Optional[set] = None,
                    episode_file_ids: Optional[set] = None) -> tuple:
    item_id = str(entry.get("id") or "")
    paths: List[str] = []
    old_hashes: set = set()
    if item_id.startswith("movie-"):
        radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
        movie = radarr.movie(int(item_id.split("-", 1)[1]))
        movie_file = movie.get("movieFile") or {}
        file_id = movie_file.get("id")
        if not file_id:
            raise ReplaceError("Radarr has no movie file to remove.")
        if movie_file.get("path"):
            paths.append(movie_file.get("path"))
        dl_id = movie_file.get("downloadId") or movie.get("downloadId") or ""
        if dl_id:
            old_hashes.add(str(dl_id).lower())
        radarr.delete_movie_file(int(file_id))
        if not movie.get("monitored"):
            movie["monitored"] = True
            radarr_put = getattr(radarr, "put", None)
            if radarr_put:
                radarr.put("/api/v3/movie/%d" % int(movie["id"]), movie)
    elif item_id.startswith("season-"):
        _prefix, series_id, season = item_id.split("-")
        sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
        files = sonarr.episode_files(int(series_id))
        episodes_raw = sonarr.episodes(int(series_id))
        episodes = {int(ep["id"]): ep for ep in episodes_raw if ep.get("id")}
        allowed_file_ids = set(episode_file_ids) if episode_file_ids else set()
        if folder:
            root = os.path.normpath(folder)
            wanted = set()
            for candidate in sonarr.manual_import(folder, int(series_id)) or []:
                path = str(candidate.get("path") or "")
                if path:
                    path = os.path.normpath(path)
                    if path != root and not path.startswith(root.rstrip("/") + "/"):
                        continue
                if re.search(r"(?:^|[._ -])(sample|trailer)(?:[._ -]|$)",
                             os.path.basename(path), re.IGNORECASE):
                    continue
                for ep in candidate.get("episodes") or []:
                    if isinstance(ep, dict) and ep.get("id") is not None:
                        wanted.add(int(ep["id"]))
            if not wanted:
                raise ReplaceError("Sonarr could not match the download to episodes. The current files were left in place.")
            linked = {int(ep.get("episodeFileId") or 0) for ident, ep in episodes.items() if ident in wanted}
            files = [f for f in files if int(f.get("id") or 0) in linked
                     or int(f.get("episodeId") or 0) in wanted]
        elif episode_ids:
            for ep in episodes_raw:
                if ep.get("id") is not None and int(ep["id"]) in episode_ids and ep.get("episodeFileId"):
                    allowed_file_ids.add(int(ep["episodeFileId"]))
        removed = 0
        for episode_file in files:
            fid = episode_file.get("id")
            if fid is None:
                continue
            if allowed_file_ids and int(fid) not in allowed_file_ids:
                continue
            if not allowed_file_ids and episode_ids:
                ep_id = int(episode_file.get("episodeId") or 0)
                if ep_id not in episode_ids:
                    continue
            season_no = episode_file.get("seasonNumber")
            if season_no is None:
                linked = episodes.get(int(episode_file.get("episodeId") or 0)) or {}
                season_no = linked.get("seasonNumber")
            if season_no is None or int(season_no) != int(season):
                continue
            if episode_file.get("path"):
                paths.append(episode_file.get("path"))
            dl_id = episode_file.get("downloadId") or ""
            if dl_id:
                old_hashes.add(str(dl_id).lower())
            sonarr.delete_episode_file(int(fid))
            removed += 1
        if not removed:
            raise ReplaceError("Sonarr has no episode files for that season.")
    return paths, old_hashes


def _remove_torrents(cfg: Config, paths: List[str],
                     old_hashes: Optional[set] = None,
                     exclude_hashes: Optional[set] = None,
                     exclude_paths: Optional[set] = None) -> None:
    if not cfg.tr_enabled or (not paths and not old_hashes):
        return
    client = library._torrent_client(cfg)
    if client is None:
        return
    torrents = transmission.list_torrents(client)
    canon_targets = {os.path.realpath(p) for p in paths if p}
    wanted_hashes = {str(h).lower() for h in (old_hashes or set()) if h}
    blocked_hashes = {str(h).lower() for h in (exclude_hashes or set()) if h}
    blocked_paths = {os.path.realpath(p) for p in (exclude_paths or set()) if p}
    to_remove: List[str] = []
    for torrent in torrents:
        t_hash = str(torrent.get("hash") or "").lower()
        if not t_hash or t_hash in blocked_hashes:
            continue
        t_files = [os.path.realpath(p) for p in (torrent.get("files") or []) if p]
        t_paths = [os.path.realpath(p) for p in (torrent.get("paths") or []) if p]
        if blocked_paths and any(p in blocked_paths or any(p.startswith(bp + os.sep) for bp in blocked_paths) for p in (t_files or t_paths)):
            continue
        matched = False
        if wanted_hashes and t_hash in wanted_hashes:
            matched = True
        elif t_files and canon_targets and all(p in canon_targets for p in t_files):
            matched = True
        elif not t_files and t_paths and canon_targets and all(p in canon_targets for p in t_paths):
            matched = True
        if matched and t_hash not in to_remove:
            to_remove.append(t_hash)
    if to_remove:
        transmission.remove_torrents(client, to_remove, delete_data=True)


def add_to_radarr(cfg: Config, item_id: str) -> Dict[str, Any]:
    entry = _entry(item_id)
    if not str(item_id).startswith("plex-"):
        raise ReplaceError("That title is already managed.")
    tmdb = _tmdb_id(entry)
    if not tmdb:
        raise ReplaceError("This film has no TMDB id, so it cannot be added automatically.")
    if library.source_of(cfg) != "live":
        return {"ok": True, "fixture": True, "message": "Added to Radarr in this sample. Search again to replace it."}
    radarr = Radarr(cfg.radarr_url, cfg.radarr_api_key)
    folders = radarr.root_folders()
    profiles = radarr.quality_profiles()
    if not folders or not profiles:
        raise ReplaceError("Radarr has no root folder or quality profile.")
    path = match.norm_path(entry.get("path") or "")
    folder = folders[0]
    best_len = -1
    for candidate in folders:
        root = match.norm_path(str(candidate.get("path") or ""))
        if not root:
            continue
        prefix = root if root == os.sep else root + os.sep
        if path == root or path.startswith(prefix):
            if len(root) > best_len:
                best_len = len(root)
                folder = candidate
    try:
        radarr.add_movie({
            "title": entry.get("title"),
            "tmdbId": int(tmdb),
            "year": int(entry.get("year") or 0),
            "qualityProfileId": int(profiles[0]["id"]),
            "rootFolderPath": folder.get("path"),
            "monitored": True,
            "minimumAvailability": "released",
            "addOptions": {"searchForMovie": False},
        })
    except ServiceError as exc:
        raise ReplaceError(str(exc), 502) from None
    library.invalidate()
    return {"ok": True, "message": "Added to Radarr and left monitored. Search again to pick a smaller file."}


# Background swaps. One worker searches and grabs, so a busy seedbox sees at
# most one swap search at a time (episode searches inside it stay capped at 3).
_BG_LOCK = threading.Lock()
_BG_QUEUE: List[str] = []
_BG_RUNNING = {"on": False}
_CANCELLED: set = set()


def _is_cancelled(item_id: str) -> bool:
    with _BG_LOCK:
        return str(item_id) in _CANCELLED
_BG_ACTIVE = ("queued", "searching", "swapping")
FIXTURE_SEARCH_SECONDS = 2.5
BACKGROUND_SEARCH_SECONDS = 15 * 60
BACKGROUND_QUEUE_SECONDS = 24 * 60 * 60
_START_LOCK = threading.RLock()
_NOTICE_LOCK = threading.Lock()
_SEARCH_DEADLINE: ContextVar = ContextVar("replacement_search_deadline", default=None)
log = logging.getLogger("headroom.replace")


def _display_title(entry: Dict[str, Any]) -> str:
    title = str(entry.get("title") or "This title")
    season = entry.get("season")
    if isinstance(season, dict):
        number = season.get("season")
        match_id = re.match(r"season-\d+-(\d+)$", str(entry.get("id") or ""))
        if number is None and match_id:
            number = int(match_id.group(1))
        sub = "S%s" % number if number is not None else str(season.get("subtitle") or "")
        if sub and sub not in title:
            title = "%s %s" % (title, sub)
    return title


def _size_text(value: int) -> str:
    return model.format_size(int(value or 0)).replace("\u00a0", " ")


def _swap_notify_kind(title: str) -> str:
    low = str(title or "").lower()
    if "skip" in low:
        return "swap_skipped"
    if "fail" in low:
        return "swap_failed"
    return "swap_complete"


def _notify(cfg: Config, store, body: str, item_id: str = "", title: str = "Swap update") -> None:
    try:
        if store is None or library.source_of(cfg) != "live":
            return
        kind = _swap_notify_kind(title)
        if hasattr(store, "setting"):
            try:
                from . import alerts
                prefs = alerts.prefs_for(cfg, store)
            except Exception:
                prefs = {}
            if not prefs.get(kind, True):
                return
        root = (cfg.base_url or "").rstrip("/")
        push.deliver(cfg, store, {"title": title or "Swap update", "body": body,
                                  "kind": kind,
                                  "url": (root + "/activity") if root else "/activity",
                                  "tag": "headroom-swap-" + item_id if item_id else "headroom-swap"})
    except Exception:
        pass


def _update_plex_service(store, item_id: str, status: str, detail: str) -> None:
    if store is None:
        return
    try:
        with _START_LOCK:
            jobs = store.replace_jobs() or {}
            job = dict(jobs.get(item_id) or {})
            if not job:
                return
            _record_service(job, "plex", status, detail)
            store.save_replace_job(item_id, job)
    except Exception:
        log.warning("Could not persist Plex service status for %s", item_id)


def _iso_to_epoch(value: Any) -> int:
    if not value:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return 0
    try:
        from datetime import datetime, timezone
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _capture_plex_added_at(cfg: Config, item_id: str, job: Dict[str, Any]) -> None:
    """Best-effort lookup of Plex's original addedAt before the file is replaced."""
    try:
        from . import fixes, plex
        server_url, token = fixes.plex_access(cfg)
        if not server_url or not token:
            return
        media_type = "movie" if str(item_id).startswith("movie-") else ("show" if str(item_id).startswith("season-") else "")
        orig_path = str(job.get("original_path") or "")
        folder = orig_path if (orig_path and os.path.isdir(orig_path)) else (os.path.dirname(orig_path) if orig_path else "")
        if not folder and str(item_id).startswith("movie-") and getattr(cfg, "radarr_url", "") and getattr(cfg, "radarr_api_key", ""):
            try:
                movie = Radarr(cfg.radarr_url, cfg.radarr_api_key, timeout=8).movie(int(str(item_id).split("-", 1)[1]))
                folder = str(movie.get("path") or "")
                if folder and not job.get("original_path"):
                    job["original_path"] = folder
                if movie.get("year") and not job.get("original_year"):
                    job["original_year"] = int(movie["year"])
                radarr_ts = _iso_to_epoch(movie.get("added"))
                if radarr_ts and not job.get("plex_added_at"):
                    job["plex_added_at"] = radarr_ts
            except (ServiceError, ValueError):
                pass
        if folder:
            plex_ts = plex.item_added_at_for_folder(
                server_url, token, folder, media_type=media_type, title=str(job.get("title") or ""))
            if plex_ts > 0:
                job["plex_added_at"] = plex_ts
    except Exception:
        return


def _swap_plex_context(cfg: Config, item_id: str, job: Dict[str, Any],
                       folder: str = "", verify_paths: Optional[List[str]] = None) -> Dict[str, Any]:
    """Resolve folder, replacement file paths, clean title/year, and original addedAt for a swapped item."""
    ctx_folder = str(folder or "")
    ctx_verify = list(verify_paths or [])
    ctx_title = str(job.get("title") or "")
    ctx_year = int(job.get("original_year") or 0) or None
    ctx_added = int(job.get("plex_added_at") or 0)

    if str(item_id).startswith("movie-") and getattr(cfg, "radarr_url", "") and getattr(cfg, "radarr_api_key", ""):
        try:
            mid = int(str(item_id).split("-", 1)[1])
            movie = Radarr(cfg.radarr_url, cfg.radarr_api_key, timeout=15).movie(mid)
            if not ctx_folder:
                ctx_folder = str(movie.get("path") or "")
            mf = movie.get("movieFile") or {}
            mf_path = str(mf.get("path") or "")
            if not mf_path and ctx_folder and mf.get("relativePath"):
                mf_path = os.path.join(ctx_folder, str(mf["relativePath"]))
            if mf_path and mf_path not in ctx_verify:
                ctx_verify.append(mf_path)
            if movie.get("title"):
                ctx_title = str(movie["title"])
            if movie.get("year"):
                ctx_year = int(movie["year"])
            if not ctx_added:
                ctx_added = _iso_to_epoch(movie.get("added"))
        except (ServiceError, ValueError):
            pass
    elif str(item_id).startswith("season-") and getattr(cfg, "sonarr_url", "") and getattr(cfg, "sonarr_api_key", ""):
        try:
            parts = str(item_id).split("-")
            sid, snum = int(parts[1]), int(parts[2])
            sonarr = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key, timeout=15)
            series = sonarr.series_one(sid)
            series_path = str(series.get("path") or "")
            if series.get("title"):
                ctx_title = str(series["title"])
            if series.get("year"):
                ctx_year = int(series["year"])
            season_files = [
                str(ef.get("path") or "")
                for ef in (sonarr.episode_files(sid) or [])
                if int(ef.get("seasonNumber") if ef.get("seasonNumber") is not None else -1) == snum and ef.get("path")
            ]
            if season_files and not ctx_verify:
                ctx_verify.extend(season_files)
            if not ctx_folder:
                dirs = {os.path.dirname(p) for p in season_files if p}
                ctx_folder = next(iter(dirs)) if len(dirs) == 1 else series_path
            if not ctx_added:
                ctx_added = _iso_to_epoch(series.get("added"))
        except (ServiceError, ValueError, IndexError):
            pass

    if not ctx_folder:
        orig_path = str(job.get("original_path") or "")
        if orig_path:
            ctx_folder = orig_path if os.path.isdir(orig_path) else os.path.dirname(orig_path)

    return {
        "folder": ctx_folder,
        "verify_paths": ctx_verify or None,
        "title": ctx_title,
        "year": ctx_year,
        "orig_added_at": ctx_added,
    }


def _sibling_swaps_active(store, item_id: str, media_type: str) -> bool:
    """Return True if another swap in the same Plex section type is actively downloading or importing."""
    if store is None or not media_type:
        return False
    prefix = "movie-" if media_type == "movie" else ("season-" if media_type == "show" else "")
    if not prefix:
        return False
    try:
        jobs = store.replace_jobs() or {}
    except Exception:
        return False
    for other_id, other in jobs.items():
        if str(other_id) == str(item_id) or not str(other_id).startswith(prefix):
            continue
        if not isinstance(other, dict) or swap_done(other):
            continue
        st = str(other.get("state") or "")
        if st in ("downloading", "grabbing", "importing", "pending", "waiting") or other.get("import_pending"):
            return True
    return False


def _refresh_plex_after_swap(cfg: Config, item_id: str, folder: str = "",
                             verify_paths: Optional[List[str]] = None,
                             store=None) -> None:
    if library.source_of(cfg) != "live":
        return
    media_type = "movie" if str(item_id).startswith("movie-") else ("show" if str(item_id).startswith("season-") else "")

    def _run() -> None:
        try:
            from . import fixes, plex
            server_url, token = fixes.plex_access(cfg)
            if not server_url or not token:
                _update_plex_service(store, item_id, "skipped", "Plex not configured")
                return
            job = dict((store.replace_jobs() or {}).get(item_id) or {}) if store is not None else {}
            ctx = _swap_plex_context(cfg, item_id, job, folder=folder, verify_paths=verify_paths)
            defer_trash = _sibling_swaps_active(store, item_id, media_type)
            res = plex.safe_refresh_and_empty_trash(
                server_url, token,
                media_type=media_type,
                folder=ctx["folder"],
                verify_paths=ctx["verify_paths"],
                title=ctx["title"],
                year=ctx["year"],
                orig_added_at=ctx["orig_added_at"],
                skip_empty_trash=defer_trash,
                wait_for_scan=bool(ctx["folder"]),
            )
            ok_detail = (
                "Library refreshed (trash cleanup deferred while other swaps finish)"
                if defer_trash
                else "Library refreshed and stale entries emptied"
            )
            if isinstance(res, dict):
                if res.get("emptied") or (res.get("refreshed") and not res.get("skipped")):
                    _update_plex_service(store, item_id, "updated", ok_detail)
                else:
                    _update_plex_service(store, item_id, "skipped", str(res.get("reason") or "Plex refresh skipped"))
            elif res:
                _update_plex_service(store, item_id, "updated", ok_detail)
            else:
                _update_plex_service(store, item_id, "skipped", "Refresh skipped while mount or file check was pending")
        except Exception as exc:
            log.warning("Plex refresh/emptyTrash failed after swap %s: %s", item_id, exc)
            _update_plex_service(store, item_id, "failed", "Plex refresh failed: %s" % exc)

    threading.Thread(target=_run, name="plex-cleanup-after-swap", daemon=True).start()


def _save_bg(store, item_id: str, **fields) -> Dict[str, Any]:
    jobs = store.replace_jobs() if store is not None else {}
    job = dict(jobs.get(item_id) or {})
    job.update(fields)
    job["background"] = True
    job["updated"] = int(time.time())
    if store is not None:
        store.save_replace_job(item_id, job)
    return job


def start_background(cfg: Config, store, ids: List[str], swap: bool = False,
                     efficient: bool = False) -> Dict[str, Any]:
    with _START_LOCK:
        return _start_background(cfg, store, list(dict.fromkeys(str(i) for i in ids if i)), swap, efficient)


def _start_background(cfg: Config, store, ids: List[str], swap: bool = False,
                      efficient: bool = False) -> Dict[str, Any]:
    """Queue swaps that search and grab the best smaller release on their own."""
    if store is None:
        raise ReplaceError("Swaps cannot be queued right now.", 503)
    accepted = []
    jobs = store.replace_jobs()
    for item_id in ids:
        item_id = str(item_id or "")
        if not item_id:
            continue
        if (jobs.get(item_id) or {}).get("state") in _BG_ACTIVE + ("downloading", "grabbing"):
            continue
        orig_bytes = 0
        orig_quality = ""
        orig_codec = ""
        orig_path = ""
        orig_year = 0
        orig_added = 0
        try:
            entry = _entry(item_id)
            title = _display_title(entry)
            orig_bytes = int(entry.get("bytes") or 0)
            orig_quality = str(entry.get("quality") or "")
            orig_codec = str(entry.get("codec") or "")
            orig_path = str(entry.get("path") or "")
            orig_year = int(entry.get("year") or 0)
            orig_added = int(entry.get("added_ts") or 0)
        except ReplaceError:
            title = item_id
        now = int(time.time())
        previous = dict(jobs.get(item_id) or {})
        queued_job: Dict[str, Any] = {
            "background": True, "state": "queued", "title": title, "at": now,
            "started_at": now, "updated": time.time(), "swap": bool(swap),
            "efficient": bool(efficient),
            "swap_mode": "older" if (efficient and not swap) else "oversized",
            "current_bytes": orig_bytes or int(previous.get("current_bytes") or 0),
            "original_quality": orig_quality or str(previous.get("original_quality") or ""),
            "original_codec": orig_codec or str(previous.get("original_codec") or ""),
            "original_path": orig_path or str(previous.get("original_path") or ""),
            "original_year": orig_year or int(previous.get("original_year") or 0),
            "plex_added_at": orig_added or int(previous.get("plex_added_at") or 0),
            "notified": False, "message": "Queued",
        }
        if previous.get("retry_previous"):
            previous = dict(previous["retry_previous"])
        if (library.source_of(cfg) == "live" and previous.get("state") == "failed"
                and previous.get("guid")
                and not previous.get("gave_up")
                and not str(previous.get("message") or "").startswith((
                    "The grab failed", "The download failed"))):
            queued_job["retry_previous"] = previous
        store.save_replace_job(item_id, queued_job)
        jobs[item_id] = {"state": "queued"}
        accepted.append(item_id)
    with _BG_LOCK:
        for item_id in accepted:
            _CANCELLED.discard(item_id)
            if item_id not in _BG_QUEUE:
                _BG_QUEUE.append(item_id)
        if accepted and not _BG_RUNNING["on"]:
            _BG_RUNNING["on"] = True
            threading.Thread(target=_bg_worker, args=(cfg, store), daemon=True,
                             name="headroom-swaps").start()
    return {"ok": True, "queued": accepted, "jobs": store.replace_jobs()}


def _resume_background(cfg: Config, store) -> None:
    """Requeue jobs left queued or searching by a restart."""
    if store is None:
        return
    with _BG_LOCK:
        if _BG_RUNNING["on"]:
            return
        saved = store.replace_jobs()
        for item_id, job in saved.items():
            if job.get("background") and job.get("state") == "swapping":
                _save_bg(store, item_id, state="failed",
                         message="Headroom restarted while starting this swap. Check Radarr or Sonarr before trying again.")
        stale = [item_id for item_id, job in saved.items()
                 if job.get("background") and job.get("state") in ("queued", "searching")]
        if not stale:
            return
        stale.sort(key=lambda i: int((saved.get(i) or {}).get("at") or 0))
        _BG_QUEUE.extend(i for i in stale if i not in _BG_QUEUE)
        _BG_RUNNING["on"] = True
    threading.Thread(target=_bg_worker, args=(cfg, store), daemon=True,
                     name="headroom-swaps").start()


def _bg_worker(cfg: Config, store) -> None:
    while True:
        with _BG_LOCK:
            if not _BG_QUEUE:
                _BG_RUNNING["on"] = False
                return
            item_id = _BG_QUEUE.pop(0)
        try:
            # The library view is stored per thread, and new worker threads start empty.
            if library.source_of(cfg) == "live":
                library.activate(cfg, store)
            _bg_one(cfg, store, item_id)
        except Exception:
            log.exception("Background swap failed for %s", item_id)
            try:
                if _is_cancelled(item_id):
                    continue
                current = store.replace_jobs().get(item_id) or {}
                if current.get("state") in ("downloading", "grabbed", "cancelled"):
                    continue
                _save_bg(store, item_id, state="failed",
                         message="The swap failed. The current file was left in place.")
                _finish_notice(cfg, store, item_id)
            except Exception:
                log.exception("Could not record background swap failure for %s", item_id)


def _bg_one(cfg: Config, store, item_id: str) -> None:
    if _is_cancelled(item_id):
        return
    job = dict((store.replace_jobs() or {}).get(item_id) or {})
    if not job.get("background") or job.get("state") not in ("queued", "searching"):
        return
    title = job.get("title") or item_id
    swap = bool(job.get("swap"))
    efficient = bool(job.get("efficient"))

    def fail(message: str) -> None:
        if _is_cancelled(item_id):
            return
        fail_ts = int(time.time())
        cur_job = dict((store.replace_jobs() or {}).get(item_id) or {})
        svcs = dict(cur_job.get("services") or {}) if isinstance(cur_job.get("services"), dict) else {}
        media_svc = _media_service_name(item_id)
        if media_svc not in svcs or svcs[media_svc].get("status") not in ("failed", "updated"):
            svcs[media_svc] = {"status": "failed", "detail": message[:240], "ts": fail_ts}
        svcs["plex"] = {"status": "unchanged", "detail": "Library file untouched", "ts": fail_ts}
        svcs["headroom"] = {"status": "updated", "detail": "Original file kept in place", "ts": fail_ts}
        _save_bg(store, item_id, state="failed", message=message, notified=False,
                 finished_at=fail_ts, services=svcs)
        _finish_notice(cfg, store, item_id)

    if time.time() - float(job.get("at") or time.time()) > BACKGROUND_QUEUE_SECONDS:
        fail("This swap waited in the queue for more than 24 hours. The current file was kept.")
        return
    _save_bg(store, item_id, state="searching", message="Searching…")
    previous = job.get("retry_previous")
    if previous and library.source_of(cfg) == "live":
        # A previous attempt may already have downloaded a replacement.
        # Resume that download rather than grabbing another copy.
        try:
            current = int(previous.get("current_bytes") or 0)
            now_bytes = _current_bytes(cfg, item_id)
            queued = _queue_rows(cfg, item_id)
        except ServiceError as exc:
            fail("Could not check the previous download. Try again. %s" % exc)
            _save_bg(store, item_id, retry_previous=previous)
            return
        completed = bool(current and now_bytes and now_bytes < current)
        if completed or any(not _queue_failed(row) for row in queued):
            resumed = dict(previous)
            resumed.update(state="downloading", notified=False, dismissed=False,
                           message="Waiting for the smaller download. The current file is still here.")
            resumed.pop("import_retries", None)
            if completed:
                _complete_swap(resumed, now_bytes, item_id=item_id)
                library.invalidate()
                library.mark_dirty(store, "library")
            store.save_replace_job(item_id, resumed)
            if not completed:
                _correct_missing_movie_message(cfg, store, item_id)
            if completed:
                _refresh_plex_after_swap(cfg, item_id, store=store)
                _finish_notice(cfg, store, item_id)
            return
        _save_bg(store, item_id, retry_previous=None)
    if library.source_of(cfg) != "live":
        time.sleep(FIXTURE_SEARCH_SECONDS)
    if _is_cancelled(item_id):
        return
    deadline = time.monotonic() + BACKGROUND_SEARCH_SECONDS
    token = _SEARCH_DEADLINE.set(deadline)
    try:
        found = search(cfg, item_id, efficient=efficient, swap=swap)
        if _is_cancelled(item_id):
            return
        if time.monotonic() > deadline:
            raise ReplaceError("The search took too long and was stopped. The current file was kept.", 504)
    except ReplaceError as exc:
        fail(str(exc))
        return
    finally:
        _SEARCH_DEADLINE.reset(token)
    if _is_cancelled(item_id):
        return
    all_releases = list(found.get("releases") or [])
    current_bytes = int(found.get("current_bytes") or 0)
    runtime_min = int(found.get("runtime_min") or 0)
    # Never grab a candidate that isn't smaller than the current file.
    smaller_releases = [r for r in all_releases if int(r.get("saved_bytes") or 0) > 0
                        and int(r.get("bytes") or 0) > 0
                        and (not current_bytes or int(r.get("bytes") or 0) < current_bytes)]
    releases = list(smaller_releases)
    quality_reason = ""
    rejected_reasons: List[str] = []
    if releases and library.source_of(cfg) == "live":
        healthy = []
        for r in releases:
            prob = _auto_swap_problem(r, runtime_min=runtime_min, efficient=efficient, swap=swap)
            if prob:
                if prob not in rejected_reasons:
                    rejected_reasons.append(prob)
            else:
                healthy.append(r)
        if not healthy and rejected_reasons:
            quality_reason = rejected_reasons[0]
        releases = healthy
    if found.get("plex_only") or not releases:
        reason = quality_reason or found.get("message") or "No smaller release found"
        done_ts = int(time.time())
        best_rej = smaller_releases[0] if smaller_releases else (all_releases[0] if all_releases else None)
        search_summary: Dict[str, Any] = {
            "candidates_total": len(all_releases),
            "smaller_count": len(smaller_releases),
            "rejected_reasons": rejected_reasons[:3],
        }
        if isinstance(best_rej, dict):
            search_summary["best_rejected_title"] = str(best_rej.get("title") or "")
            search_summary["best_rejected_bytes"] = int(best_rej.get("bytes") or 0)
        media_svc = _media_service_name(item_id)
        svcs: Dict[str, Dict[str, Any]] = {
            media_svc: {
                "status": "checked",
                "detail": "Not in Radarr yet" if found.get("plex_only") else "Searched indexers — no suitable release grabbed",
                "ts": done_ts,
            },
            "plex": {"status": "unchanged", "detail": "Library file untouched", "ts": done_ts},
            "headroom": {"status": "updated", "detail": "Marked as checked; original file kept", "ts": done_ts},
        }
        if getattr(cfg, "tr_enabled", False):
            svcs["transmission"] = {"status": "unchanged", "detail": "No download started", "ts": done_ts}
        save_fields: Dict[str, Any] = {
            "state": "no_release",
            "message": reason,
            "notified": True,
            "finished_at": done_ts,
            "can_add": bool(found.get("plex_only") and found.get("can_add")),
            "search_summary": search_summary,
            "services": svcs,
        }
        if current_bytes:
            save_fields["current_bytes"] = current_bytes
        _save_bg(store, item_id, **save_fields)
        _notify(cfg, store, "%s · %s. The current file was kept." % (title, reason.rstrip(".")), item_id,
                title="Swap skipped")
        return
    best = releases[0]
    best_title = str(best.get("title") or "")
    _save_bg(store, item_id, state="swapping", message="Swapping…",
             release_bytes=int(best.get("bytes") or 0),
             saved_bytes=int(best.get("saved_bytes") or 0),
             release_title=best_title,
             release_quality=str(best.get("quality") or ""),
             release_codec=str(best.get("codec") or ""),
             release_resolution=str(best.get("resolution") or ""),
             release_indexer=str(best.get("indexer") or ""),
             release_group=str(_release_group(best_title) or ""),
             release_seeders=int(best.get("seeders") or 0),
             release_cf_score=int(best.get("custom_format_score") or 0))
    if library.source_of(cfg) != "live" and FIXTURE_SEARCH_SECONDS:
        time.sleep(min(1.0, FIXTURE_SEARCH_SECONDS))
    if _is_cancelled(item_id):
        return
    try:
        grab(cfg, store, item_id, str(best.get("guid") or ""), int(best.get("indexer_id") or 0),
             episodes=best.get("episodes") if isinstance(best.get("episodes"), list) else None)
    except ReplaceError as exc:
        fail(str(exc))
        return
    after = dict((store.replace_jobs() or {}).get(item_id) or {})
    if after.get("state") == "grabbed" and library.source_of(cfg) != "live":
        saved = int(best.get("saved_bytes") or 0)
        _save_bg(store, item_id, notified=True,
                 message="Swapped · saved about %s (sample data)" % _size_text(saved))
        return
    _finish_notice(cfg, store, item_id)


def _finish_notice(cfg: Config, store, item_id: str) -> None:
    with _NOTICE_LOCK:
        _send_finish_notice(cfg, store, item_id)


def _send_finish_notice(cfg: Config, store, item_id: str) -> None:
    job = dict((store.replace_jobs() or {}).get(item_id) or {})
    if not job.get("background") or job.get("notified"):
        return
    if job.get("state") not in ("grabbed", "failed"):
        return
    title = job.get("title") or item_id
    if job.get("state") == "grabbed":
        current = int(job.get("current_bytes") or 0)
        new = int(job.get("new_bytes") or 0)
        saved = current - new if current and new and new < current else int(job.get("saved_bytes") or 0)
        body = "Swapped %s · saved %s" % (title, _size_text(saved))
        notice_title = "Swap complete"
        _save_bg(store, item_id, notified=True, saved_bytes=saved,
                 message="Swapped · saved %s" % _size_text(saved))
    else:
        body = "%s · %s" % (title, job.get("message") or "The swap failed.")
        notice_title = "Swap failed"
        _save_bg(store, item_id, notified=True)
    _notify(cfg, store, body, item_id, title=notice_title)


def clear_stale_failures(store) -> None:
    """Hide earlier failures after a successful sync, retaining download details for retries."""
    if store is None:
        return
    with _START_LOCK:
        for item_id, job in store.replace_jobs().items():
            if job.get("state") in ("failed", "no_release") and not job.get("dismissed"):
                if _recoverable_failure(job):
                    continue
                job = dict(job)
                job["dismissed"] = True
                store.save_replace_job(item_id, job)


def _recoverable_failure(job: Dict) -> bool:
    if job.get("state") != "failed" or job.get("recovered") or not job.get("guid"):
        return False
    message = str(job.get("message") or "")
    if message == MISSING_TITLE_MESSAGE:
        return True
    if message.startswith("The replacement downloaded, but it could not be imported."):
        return _import_race(ServiceError("Radarr", message))
    return False


def _replacement_confirmed(cfg: Config, item_id: str, job: Dict, now_bytes: int) -> bool:
    """Whether the manager now holds a smaller file from the grabbed replacement."""
    current = int(job.get("current_bytes") or 0)
    if not (current and now_bytes and now_bytes < current):
        return False
    if not item_id.startswith("movie-"):
        return True
    movie = Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(item_id.split("-", 1)[1]))
    file = movie.get("movieFile") or {}
    expected = int(job.get("release_bytes") or 0)
    if expected and abs(now_bytes - expected) <= max(1024 * 1024, expected * 0.02):
        return True
    release = re.sub(r"[^a-z0-9]", "", str(job.get("release_title") or "").lower())
    names = " ".join(str(file.get(k) or "") for k in ("sceneName", "relativePath", "originalFilePath"))
    names = re.sub(r"[^a-z0-9]", "", names.lower())
    if release and release in names:
        return True
    # Without release details, the smaller size recorded by the manager is the
    # same evidence used for an ordinary active swap.
    return not release and not expected


def _recover_failed_jobs(cfg: Config, store) -> None:
    """Reconcile saved failures with the manager without grabbing another release."""
    now = time.time()
    for item_id, original in list(store.replace_jobs().items()):
        job = dict(original)
        if job.get("state") != "failed" or not job.get("guid"):
            continue
        if job.get("gave_up") and item_id.startswith("season-"):
            continue
        if not (item_id.startswith("movie-") or item_id.startswith("season-")):
            continue
        key = (str(getattr(store, "path", id(store))), item_id)
        checked_key = key + (str(job.get("guid")), str(job.get("at")), str(job.get("message")))
        last = _FAILED_CHECKED.get(checked_key, 0)
        legacy = _recoverable_failure(job)
        if not legacy and last and now - last < 60:
            continue
        try:
            now_bytes = _current_bytes(cfg, item_id)
            completed = _replacement_confirmed(cfg, item_id, job, now_bytes)
            queued = _queue_rows(cfg, item_id) if legacy and not completed else []
        except ServiceError as exc:
            # Keep the saved job and try again on a later monitor pass.
            log.warning("Could not reconcile failed swap %s: %s", item_id, exc)
            continue
        _FAILED_CHECKED[checked_key] = now
        updated = None
        if completed:
            updated = dict(job)
            done_ts = int(time.time())
            updated.update(state="grabbed", new_bytes=now_bytes, dismissed=False,
                           recovered=True, notified=False, finished_at=done_ts,
                           saved_bytes=int(job["current_bytes"]) - now_bytes,
                           message="Swapped · saved %s" % _size_text(int(job["current_bytes"]) - now_bytes))
            _record_service(updated, _media_service_name(item_id), "updated",
                            "Imported replacement and removed old file", done_ts)
            if "plex" not in (updated.get("services") or {}):
                _record_service(updated, "plex", "pending", "Refreshing Plex and emptying trash", done_ts)
            _record_service(updated, "headroom", "updated", "Library cache updated", done_ts)
        elif legacy and any(not _queue_failed(row) for row in queued):
            updated = dict(job)
            updated.update(state="downloading", notified=False, dismissed=False, recovered=True,
                           message="Waiting for the smaller download. The current file is still here.")
            updated.pop("import_retries", None)
        if updated is not None:
            with _START_LOCK:
                # Do not overwrite a retry that the user started meanwhile.
                if store.replace_jobs().get(item_id) != original:
                    continue
                store.save_replace_job(item_id, updated)
        if completed:
            library.invalidate()
            library.mark_dirty(store, "library")
            _refresh_plex_after_swap(cfg, item_id, store=store)
    if len(_FAILED_CHECKED) > 1000:
        for key, stamp in list(_FAILED_CHECKED.items()):
            if now - stamp >= 60:
                _FAILED_CHECKED.pop(key, None)


_FAILED_CHECKED: Dict[tuple, float] = {}


def swap_done(job: Dict) -> bool:
    """Recognise completed swaps, including jobs saved by earlier versions."""
    if not job:
        return False
    state = job.get("state")
    message = str(job.get("message") or "")
    if "The sample keeps the current file" in message:
        return False
    completed_message = message.startswith("Swapped") or message in (
        "Grabbed. The smaller file is in the library.",
        "Grabbed. The smaller file replaced the old one.",
    )
    if state == "grabbed":
        current = int(job.get("current_bytes") or 0)
        new = int(job.get("new_bytes") or 0)
        return bool(completed_message or (current and new and new < current) or
                    (not message and job.get("background")))
    # A saved completion message is authoritative even if an older record kept
    # an active state. New queued swaps have their own messages.
    return state in ("downloading", "grabbing", "pending", "waiting", "swapping") and completed_message and not job.get("import_pending")


def completed_job(job: Dict) -> Dict:
    if not swap_done(job):
        return job
    out = dict(job)
    current = int(out.get("current_bytes") or 0)
    new = int(out.get("new_bytes") or 0)
    saved = int(out.get("saved_bytes") or 0)
    if current and new and new < current:
        saved = current - new
    elif not saved:
        release = int(out.get("release_bytes") or 0)
        if current and release and release < current:
            saved = current - release
    out["state"] = "grabbed"
    out["done"] = True
    if saved > 0:
        out["saved_bytes"] = saved
        out["message"] = ("Swapped · saved about %s (sample data)" % _size_text(saved)
                          if "(sample data)" in str(job.get("message") or "")
                          else "Swapped · saved %s" % _size_text(saved))
    else:
        message = str(job.get("message") or "")
        out["message"] = message if message.startswith("Swapped · saved ") else "Swapped"
    return out


def _complete_swap(job: Dict, new: int, item_id: str = "") -> None:
    done_ts = int(time.time())
    job.update(state="grabbed", message="Swapped", finished_at=done_ts)
    if new:
        job["new_bytes"] = int(new)
    job.update(completed_job(dict(job, message="Swapped")))
    is_tv = str(item_id).startswith(("season-", "show-")) or bool(job.get("episode_ids") or job.get("season_imports"))
    _record_service(job, "sonarr" if is_tv else "radarr", "updated",
                    "Imported replacement and removed old file", done_ts)
    existing_svcs = job.get("services") if isinstance(job.get("services"), dict) else {}
    if "plex" not in existing_svcs:
        _record_service(job, "plex", "pending", "Refreshing Plex and emptying trash", done_ts)
    _record_service(job, "headroom", "updated", "Library cache updated", done_ts)


def stale_completed(item: Dict, jobs: Dict[str, Dict]) -> bool:
    """Completed swaps leave the candidate lists, even when the cached size differs."""
    job = jobs.get(str(item.get("id") or "")) or {}
    if not swap_done(job):
        return False
    current = int(job.get("current_bytes") or 0)
    size = int(item.get("bytes") or 0)
    # A later replacement larger than the original can become a candidate again.
    if current and size > current * 1.02:
        return False
    return True


def no_good_swap(item: Dict, jobs: Dict[str, Dict]) -> Optional[Dict]:
    """Return the no_release job when a checked title has no good swap and hasn't changed on disk."""
    job = jobs.get(str(item.get("id") or "")) or {}
    if job.get("state") != "no_release" or job.get("can_add"):
        return None
    current = int(job.get("current_bytes") or 0)
    size = int(item.get("bytes") or 0)
    # If the file on disk was replaced with a meaningfully different copy, surface it again.
    if current and size and abs(size - current) > max(current * 0.02, 1024 * 1024):
        return None
    return job


def attempted_swap(item: Dict, jobs: Dict[str, Dict]) -> Optional[Dict]:
    """Return failed/no_release swap jobs when the file on disk hasn't changed meaningfully."""
    job = jobs.get(str(item.get("id") or "")) or {}
    if swap_done(job):
        return None
    if job.get("state") not in ("failed", "no_release"):
        return None
    current = int(job.get("current_bytes") or 0)
    size = int(item.get("bytes") or 0)
    if current and size and abs(size - current) > max(current * 0.02, 1024 * 1024):
        return None
    return job


def cancel_swap(cfg: Config, store, item_id: str) -> Dict[str, Any]:
    """Cancel a queued, searching, or downloading swap safely without touching library files."""
    item_id = str(item_id or "").strip()
    if store is None or not item_id:
        raise ReplaceError("Swap cannot be cancelled right now.", 400)
    with _BG_LOCK:
        while item_id in _BG_QUEUE:
            _BG_QUEUE.remove(item_id)
    with _advance_lock(store, item_id):
        job = dict((store.replace_jobs() or {}).get(item_id) or {})
        if not job:
            raise ReplaceError("This swap was not found.", 404)
        if swap_done(job):
            raise ReplaceError("This swap is already finished.", 409)
        st = str(job.get("state") or "")
        if st in ("importing", "grabbing") or job.get("import_pending"):
            raise ReplaceError("This swap is already importing and cannot be cancelled safely.", 409)
        now = int(time.time())
        media_svc = _media_service_name(item_id)
        if st in ("queued", "searching", "swapping"):
            with _BG_LOCK:
                _CANCELLED.add(item_id)
            job.update({
                "state": "cancelled",
                "finished_at": now,
                "updated": now,
                "notified": True,
                "message": "Cancelled before grabbing. The original file was kept.",
            })
            _record_service(job, media_svc, "unchanged", "Cancelled before grabbing", now)
            _record_service(job, "plex", "unchanged", "Library file untouched", now)
            _record_service(job, "headroom", "updated", "Cancelled by user", now)
            store.save_replace_job(item_id, job)
            return {"ok": True, "state": "cancelled", "message": job["message"]}
        if st in ("downloading", "pending", "waiting"):
            removed_count = 0
            if library.source_of(cfg) == "live":
                from . import stalls
                rows = _queue_rows(cfg, item_id)
                if item_id.startswith("movie-"):
                    matched = stalls._movie_rows(job, rows) or [r for r in rows if _match_queue_download(r, job)]
                else:
                    matched = [r for r in rows if _match_queue_download(r, job)]
                for q in matched:
                    if str(q.get("trackedDownloadState") or "").lower() in ("importing", "imported"):
                        raise ReplaceError("Download is already importing and cannot be cancelled safely.", 409)
                # Guard against deleting anything pointing inside the media library folder.
                lib_folder = ""
                try:
                    if item_id.startswith("movie-"):
                        movie = Radarr(cfg.radarr_url, cfg.radarr_api_key).movie(int(item_id.split("-", 1)[1]))
                        lib_folder = str(movie.get("path") or "")
                    elif item_id.startswith("season-"):
                        series = Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).series_one(int(item_id.split("-")[1]))
                        lib_folder = str(series.get("path") or "")
                except ServiceError:
                    lib_folder = ""
                if lib_folder:
                    for q in matched:
                        out_dir = _output_folder(q)
                        if out_dir and stalls._inside(out_dir, lib_folder):
                            raise ReplaceError("Download points inside the library folder; refusing to remove it.", 409)
                client = stalls.client_for(cfg, item_id)
                seen_keys: set = set()
                for q in matched:
                    qid = q.get("id")
                    if qid is None:
                        continue
                    did = str(q.get("downloadId") or "").strip().lower()
                    dedup_key = did or ("queue-%s" % qid)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    try:
                        client.delete("/api/v3/queue/%d" % int(qid), {
                            "removeFromClient": "true",
                            "blocklist": "false",
                            "skipRedownload": "true",
                        })
                        removed_count += 1
                    except ServiceError as exc:
                        raise ReplaceError("Could not remove download from queue: %s" % exc, 502) from None
            with _BG_LOCK:
                _CANCELLED.add(item_id)
            job.pop("stall_pending", None)
            job.pop("download_status", None)
            msg = (
                "Cancelled — download removed and original file kept."
                if removed_count
                else "Cancelled. The original file was kept."
            )
            job.update({
                "state": "cancelled",
                "finished_at": now,
                "updated": now,
                "notified": True,
                "message": msg,
            })
            _record_service(
                job, media_svc,
                "updated" if removed_count else "unchanged",
                "Removed download from queue" if removed_count else "No matching queue item remained",
                now,
            )
            if getattr(cfg, "tr_enabled", False) and removed_count:
                _record_service(job, "transmission", "updated", "Removed download from client", now)
            _record_service(job, "plex", "unchanged", "Library file untouched", now)
            _record_service(job, "headroom", "updated", "Cancelled by user", now)
            store.save_replace_job(item_id, job)
            return {"ok": True, "state": "cancelled", "message": msg}
        raise ReplaceError("This swap is no longer active.", 409)


def status(cfg: Config, store) -> Dict[str, Any]:
    _resume_background(cfg, store)
    jobs = store.replace_jobs() if store is not None else {}
    if not jobs:
        return {"jobs": {}}
    now = time.time()
    should_check = False
    if library.source_of(cfg) == "live":
        with _QUEUE_LOCK:
            if now - _queue_checked["at"] >= _QUEUE_GAP:
                _queue_checked["at"] = now
                should_check = True
    if should_check:
        _recover_failed_jobs(cfg, store)
        jobs = store.replace_jobs()
        for item_id, job in list(jobs.items()):
            if job.get("background") and job.get("state") in _BG_ACTIVE:
                continue
            if job.get("state") in ("grabbing", "downloading", "pending", "waiting") and not swap_done(job):
                try:
                    # Completing a previous swap clears this thread's library view.
                    if model._RUNTIME.get("view") is None and model._RUNTIME.get("payloads") is None:
                        _activate_library(cfg, store)
                    elif library.published_view(store) is not None:
                        view = library.published_view(store)
                        model.set_live(True)
                        model.use_runtime(None, int(time.time()), view)
                    if advance_swap(cfg, store, item_id):
                        _finish_notice(cfg, store, item_id)
                except ServiceError:
                    continue
                except Exception:
                    log.exception("Background swap check failed for %s", item_id)
    for item_id, job in list(jobs.items()):
        if job.get("background") and not job.get("notified") and job.get("state") in ("grabbed", "failed"):
            _finish_notice(cfg, store, item_id)
    jobs = store.replace_jobs() if store is not None else jobs
    with _BG_LOCK:
        queued = len(_BG_QUEUE)
    displayed = {item_id: completed_job(job) for item_id, job in jobs.items()}
    return {"jobs": displayed, "queued": queued,
            "completed": sum(1 for job in displayed.values() if swap_done(job))}


_INTERNAL_JOB_FIELDS = frozenset({
    "downloads",
    "tried",
    "guid",
    "season_imports",
    "removed_downloads",
    "episode_releases",
    "episode_ids",
    "episode_file_ids",
    "grabbed_episode_ids",
    "replaced_episode_ids",
})


def public_status(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Strip internal tracking blobs from replace.status() before sending to browsers."""
    raw_jobs = payload.get("jobs") or {}
    clean_jobs: Dict[str, Dict[str, Any]] = {}
    for item_id, job in raw_jobs.items():
        if not isinstance(job, dict):
            continue
        slim = {k: v for k, v in job.items() if k not in _INTERNAL_JOB_FIELDS}
        if "import_pending" in slim:
            slim["import_pending"] = bool(slim["import_pending"])
        clean_jobs[item_id] = slim
    out = dict(payload)
    out["jobs"] = clean_jobs
    return out


def check_background(cfg: Config, store) -> None:
    """Advance queued swaps and downloads even when no browser is open."""
    if store is None:
        return
    if store.replace_jobs():
        library.activate(cfg, store)
        status(cfg, store)


def _refresh_jobs(cfg: Config, store, jobs: Dict[str, Dict]) -> None:
    pending = [item_id for item_id, job in jobs.items() if job.get("state") == "pending"]
    if not pending:
        return
    queued = set()
    try:
        if cfg.radarr_url:
            for row in Radarr(cfg.radarr_url, cfg.radarr_api_key).queue():
                movie_id = row.get("movieId")
                if movie_id:
                    queued.add("movie-%s" % movie_id)
        if cfg.sonarr_url:
            for row in Sonarr(cfg.sonarr_url, cfg.sonarr_api_key).queue():
                series_id = row.get("seriesId")
                season = row.get("seasonNumber")
                if series_id and season:
                    queued.add("season-%s-%s" % (series_id, season))
    except ServiceError:
        return
    for item_id in pending:
        if item_id in queued:
            continue
        job = dict(jobs[item_id])
        # Still pending until a later library sync sees the new file. Leave the
        # row marked so the page can say the download is no longer queued.
        if int(time.time()) - int(job.get("at") or 0) > 120:
            job["state"] = "waiting"
            store.save_replace_job(item_id, job)


def _tmdb_id(entry: Dict) -> Optional[str]:
    for guid in (entry.get("links_src") or {}).get("guids") or entry.get("guids") or []:
        text = str(guid)
        if "tmdb" in text:
            digits = "".join(ch for ch in text if ch.isdigit())
            if digits:
                return digits
    return None


def _fixture_releases(current: int, efficient: bool, target: Optional[int] = None,
                      expected: Optional[int] = None, swap: bool = False, hdr: bool = False,
                      resolution: str = "") -> List[Dict]:
    current = current or 20 * 1024 ** 3
    if swap:
        cap = int(current * 0.70)
        if expected:
            cap = min(cap, int(expected * 1.25))
        cap = max(cap, 1)
        rows = [
            {"guid": "fix-hevc", "indexer_id": 1, "indexer": "Sample", "title": "Smaller HEVC",
             "bytes": int(cap * 0.92), "codec": "HEVC", "resolution": resolution or "1080p", "seeders": 42,
             "quality": "WEBDL-%s" % (resolution or "1080p")},
            {"guid": "fix-av1", "indexer_id": 1, "indexer": "Sample", "title": "Smaller AV1",
             "bytes": int(cap * 0.80), "codec": "AV1", "resolution": resolution or "1080p", "seeders": 8,
             "quality": "WEBDL-%s" % (resolution or "1080p")},
        ]
        for row in rows:
            row["saved_bytes"] = current - int(row["bytes"])
        if hdr:
            rows = []
        return _rank([row for row in rows if row["saved_bytes"] > 0])
    rows = [
        {"guid": "fix-hevc", "indexer_id": 1, "indexer": "Sample", "title": "Smaller HEVC",
         "bytes": int(current * 0.45), "saved_bytes": int(current * 0.55),
         "codec": "HEVC", "resolution": "1080p", "seeders": 42, "quality": "WEBDL-1080p"},
        {"guid": "fix-av1", "indexer_id": 1, "indexer": "Sample", "title": "Smaller AV1",
         "bytes": int(current * 0.38), "saved_bytes": int(current * 0.62),
         "codec": "AV1", "resolution": "1080p", "seeders": 8, "quality": "WEBDL-1080p"},
        {"guid": "fix-h264", "indexer_id": 2, "indexer": "Sample", "title": "Smaller H.264",
         "bytes": int(current * 0.7), "saved_bytes": int(current * 0.3),
         "codec": "H.264", "resolution": "1080p", "seeders": 20, "quality": "WEBDL-1080p"},
    ]
    if efficient:
        rows = [row for row in rows if row["codec"] in ("HEVC", "AV1")]
    if target:
        rows = [row for row in rows if int(row["saved_bytes"]) >= int(target)]
    return _rank(rows)
