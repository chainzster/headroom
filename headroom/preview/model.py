"""Join preview fixtures into the design-preview view model."""

from __future__ import annotations

import contextvars
import json
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

_RES_TOKEN = re.compile(r"(2160|1440|1080|720|576|480)p?")

from .. import categories, localdb, match

NOW = int(datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc).timestamp())
GiB = 1024 ** 3
DAY = 86400
MONTH_DAYS = 30.44

TYPICAL_BITRATE_MBPS = {
    "480p": 4.0, "576p": 5.0, "720p": 6.0, "1080p": 8.0, "2160p": 22.0,
}
# Oversized targets. TYPICAL_BITRATE_MBPS stays in use elsewhere.
OVERSIZED_TARGET_MBPS = {
    "movie": {"480p": 1.5, "720p": 2.5, "1080p": 3.5, "2160p": 12.0},
    "tv": {"480p": 1.25, "720p": 2.5, "1080p": 4.5, "2160p": 12.0},
}
OVERSIZED_RATIO = 2.0
OVERSIZED_MOVIE_MIN_SAVING = 2 * GiB
OVERSIZED_TV_FILE_MIN_SAVING = int(0.15 * GiB)
OVERSIZED_TV_SEASON_MIN_SAVING = 2 * GiB
_RUNTIME_CLOCK = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.\d+)?$")
_RES_TOKEN = re.compile(r"(2160|1080|720|576|480)\s*[pi]?", re.I)
GRACE_DAYS = 90
ACTIVE_DAYS = 365
INACTIVE_DAYS = 182
ABANDON_DAYS = 90
PLAN_CAP_GB = 2000
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
WATCH_VERSION = 13
FAVOURITE_MAX_AGE = 3 * 365 * DAY
INCOMPLETE_MIN_BYTES = 10 * 1024 * 1024
DEFAULT_TV_MIN = 45
DEFAULT_FILM_MIN = 110
H264_MIN_BYTES = 2 * GiB
H264_MIN_SAVING = 1 * GiB
H264_MIN_RATIO = 0.30
_YEAR_TAIL = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")


def _blank_runtime() -> Dict[str, Any]:
    return {
        "payloads": None, "now": None, "view": None, "live": False,
        "cache": {}, "history_start": None, "history_start_ready": False,
        "settings": None,
    }


_RUNTIME_VAR = contextvars.ContextVar("headroom_runtime")


class _RuntimeProxy:
    """Per-context library state. A page request cannot replace a rebuild's payloads."""

    def _data(self) -> Dict[str, Any]:
        data = _RUNTIME_VAR.get(None)
        if data is None:
            data = _blank_runtime()
            _RUNTIME_VAR.set(data)
        return data

    def __getitem__(self, key: str) -> Any:
        return self._data()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data()[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        return self._data().get(key, default)


_RUNTIME = _RuntimeProxy()


def clock() -> int:
    if _RUNTIME["now"] is not None:
        return int(_RUNTIME["now"])
    return NOW


def set_live(live: bool) -> None:
    _RUNTIME["live"] = bool(live)


def use_runtime(payloads: Optional[Dict[str, Any]], now: Optional[int],
                view: Optional[Dict[str, Any]] = None) -> None:
    live = bool(_RUNTIME.get("live"))
    data = _blank_runtime()
    data["payloads"] = payloads
    data["now"] = now
    data["view"] = view
    data["live"] = live
    _RUNTIME_VAR.set(data)


def clear_runtime() -> None:
    _RUNTIME_VAR.set(_blank_runtime())


def _cache() -> Dict[str, Any]:
    cache = _RUNTIME.get("cache")
    if cache is None:
        cache = {}
        _RUNTIME["cache"] = cache
    return cache

DEFAULT_LINKS = {
    "radarr_url": "https://radarr.example",
    "sonarr_url": "https://sonarr.example",
    "plex_url": "https://app.plex.tv/desktop",
    "plex_server_id": "preview",
    "tautulli_url": "https://tautulli.example",
    "transmission_url": "https://transmission.example",
}


def _load(name: str) -> Any:
    payloads = _RUNTIME["payloads"]
    if payloads is not None:
        if name not in payloads:
            raise KeyError("live library snapshot is missing %s" % name)
        return payloads[name]
    if _RUNTIME.get("live"):
        raise KeyError("live library has no snapshot for %s" % name)
    cache = _cache()
    if name not in cache:
        with open(os.path.join(FIXTURES_DIR, name), encoding="utf-8") as fh:
            cache[name] = json.load(fh)
    return cache[name]


def _rows(name: str) -> List[Dict]:
    return list(_load(name)["response"]["data"]["data"])


def _optional_rows(name: str) -> List[Dict]:
    payloads = _RUNTIME["payloads"]
    if payloads is None or name not in payloads:
        return []
    rows = payloads.get(name) or []
    return list(rows) if isinstance(rows, list) else []


def _optional_payload(name: str, default: Any) -> Any:
    payloads = _RUNTIME["payloads"]
    if payloads is not None:
        value = payloads.get(name)
        return default if value is None else value
    if _RUNTIME.get("live"):
        return default
    path = os.path.join(FIXTURES_DIR, name)
    cache = _cache()
    if name not in cache:
        if not os.path.isfile(path):
            return default
        with open(path, encoding="utf-8") as fh:
            cache[name] = json.load(fh)
    return cache[name]


def parse_ts(value: Any) -> Optional[int]:
    if value in (None, "", 0, "0") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        number = int(value)
        if 1000 <= number < 10000:
            return int(datetime(number, 1, 1, tzinfo=timezone.utc).timestamp())
        return number
    text = str(value).strip()
    if text.isdigit():
        number = int(text)
        if 1000 <= number < 10000:
            return int(datetime(number, 1, 1, tzinfo=timezone.utc).timestamp())
        return number
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


_AVATAR_MAP_CACHE: Dict[str, Any] = {"rows_id": None, "map": {}}


def _avatar_map() -> Dict[str, str]:
    rows = _rows("get_users_table.json")
    rows_id = id(rows)
    if _AVATAR_MAP_CACHE.get("rows_id") == rows_id:
        return _AVATAR_MAP_CACHE["map"]
    mapping: Dict[str, str] = {}
    for row in rows:
        label = row.get("friendly_name") or row.get("username") or ""
        uid = row.get("user_id")
        if label and uid not in (None, "") and label not in mapping:
            mapping[label] = "/avatar/%s" % uid
    _AVATAR_MAP_CACHE["rows_id"] = rows_id
    _AVATAR_MAP_CACHE["map"] = mapping
    return mapping


def _avatar_url(name: str) -> str:
    if not _RUNTIME.get("live"):
        return ""
    return _avatar_map().get(name, "")


def user_hue(name: str) -> int:
    total = 0
    for ch in name:
        total = (total * 33 + ord(ch)) % 360
    return total


def home_path(path: str) -> str:
    prefix = "/home/preview/"
    return "~/" + path[len(prefix):] if path.startswith(prefix) else path


def tidy_quality(label: str) -> str:
    text = str(label or "").strip()
    if not text:
        return ""
    text = text.replace("WEB-DL", "Web").replace("WEBRip", "Web").replace("Bluray", "Blu-ray").replace("HDTV", "HD TV")
    if text in ("2160p", "UHD"):
        return "4K"
    parts = text.split()
    if len(parts) >= 2 and (parts[-1].endswith("p") or parts[-1] == "4K"):
        res = "4K" if parts[-1] in ("2160p", "UHD") else parts[-1]
        kind = " ".join(parts[:-1])
        if kind and "·" not in text:
            return "%s · %s" % (res, kind)
    return text.replace("2160p", "4K")


def quality_label(quality: Dict, resolution: str) -> str:
    name = str(quality.get("name") or "")
    source = str(quality.get("source") or "").lower()
    modifier = str(quality.get("modifier") or "").lower()
    res = quality.get("resolution")
    label = ("%sp" % res) if res else resolution
    if label in ("2160p", "UHD"):
        label = "4K"
    kind = ""
    if modifier == "remux" or "remux" in name.lower():
        kind = "Remux"
    elif source in ("webdl", "webrip", "web") or "web" in name.lower():
        kind = "Web"
    elif source == "bluray" or "bluray" in name.lower() or "blu-ray" in name.lower():
        kind = "Blu-ray"
    elif "hdtv" in source or "hdtv" in name.lower() or "hd tv" in name.lower():
        kind = "HD TV"
    elif name:
        kind = name.replace("-", " ").replace("Bluray", "Blu-ray").replace("WEB-DL", "Web")
    if kind and label:
        return "%s · %s" % (label, kind)
    return kind or label or "Web"


def resolution_label(value: Any) -> str:
    text = str(value or "1080").lower()
    if "4k" in text or "uhd" in text:
        return "2160p"
    token = _RES_TOKEN.search(text)
    if token:
        height = int(token.group(1))
    else:
        if "x" in text:
            text = text.split("x")[-1]
        digits = "".join(ch for ch in text if ch.isdigit()) or "1080"
        height = int(digits)
    if height >= 2000:
        return "2160p"
    if height >= 1000:
        return "1080p"
    if height >= 700:
        return "720p"
    return "480p"


def duration_minutes(value: Any) -> int:
    """Tautulli and Plex durations are usually milliseconds. Sonarr runtime is minutes."""
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if amount <= 0:
        return 0
    if amount >= 1000:
        return max(1, int(round(amount / 60000.0)))
    if amount > 180:
        return max(1, int(round(amount / 60.0)))
    return max(1, int(round(amount)))


def estimate_runtime(kind: str, primary: Any = 0, fallback: Any = 0, episodes: int = 1) -> int:
    """Sonarr/Radarr runtime, then Plex or Tautulli duration, then a default.

    A season total is the sum of its episodes. When only a per-episode or
    average length is known, multiply by the episode count.
    """
    count = max(int(episodes or 1), 1)
    minutes = int(primary or 0)
    if minutes > 0:
        return minutes
    each = duration_minutes(fallback)
    if kind == "movie":
        return each or DEFAULT_FILM_MIN
    if each <= 0:
        each = DEFAULT_TV_MIN
    elif count > 1 and each > DEFAULT_TV_MIN * 2 and each >= 90:
        # Already a season total, not one episode.
        return each
    return each * count


def typical_bytes(runtime_min: int, resolution: str) -> int:
    if int(runtime_min or 0) <= 0:
        return 0
    mbps = TYPICAL_BITRATE_MBPS.get(resolution, TYPICAL_BITRATE_MBPS["1080p"])
    return int(int(runtime_min) * 60 * mbps * 1000000 / 8)


def bitrate_mbps(size: int, runtime_min: int) -> float:
    return round(size * 8 / (max(int(runtime_min), 1) * 60) / 1000000.0, 1)


def oversized_resolution(quality_resolution=None, width=None, height=None, filename="") -> str:
    """Map a file to an Oversized resolution. SD and 576p become 480p.

    Width counts as well as height, so a cropped 1920-wide picture stays 1080p.
    """
    label = ""
    raw = quality_resolution
    if raw not in (None, "", 0, "0"):
        label = _oversized_bucket(raw, None)
    if not label and (width or height):
        label = _oversized_bucket(height, width)
    if not label and filename:
        hit = _RES_TOKEN.search(os.path.basename(str(filename)))
        if hit:
            label = _oversized_bucket(hit.group(1), None)
    return label


def _oversized_bucket(height_value, width_value) -> str:
    height = _dimension(height_value)
    width = _dimension(width_value)
    if height <= 0 and width <= 0:
        text = str(height_value or "").lower()
        if "2160" in text or "4k" in text:
            return "2160p"
        if "1080" in text:
            return "1080p"
        if "720" in text:
            return "720p"
        if "576" in text or "480" in text or text in ("sd", "ntsc", "pal"):
            return "480p"
        return ""
    if width >= 3000 or height >= 2000:
        return "2160p"
    if width >= 1600 or height >= 1000:
        return "1080p"
    if width >= 1100 or height >= 700:
        return "720p"
    return "480p"


def _dimension(value) -> int:
    try:
        number = int(float(value or 0))
    except (TypeError, ValueError):
        digits = "".join(ch for ch in str(value or "") if ch.isdigit())
        number = int(digits) if digits else 0
    return number if number > 0 else 0


def oversized_runtime_min(*values) -> int:
    """First positive runtime, in minutes. Unknown stays 0."""
    for value in values:
        minutes = _runtime_minutes(value)
        if minutes > 0:
            return minutes
    return 0


def _runtime_minutes(value) -> int:
    if value in (None, "", 0, "0"):
        return 0
    if isinstance(value, str):
        text = value.strip()
        hit = _RUNTIME_CLOCK.match(text)
        if hit:
            hours = int(hit.group(1) or 0)
            return hours * 60 + int(hit.group(2))
        try:
            value = float(text)
        except ValueError:
            return 0
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0
    if amount <= 0:
        return 0
    if amount >= 1000:
        return max(1, int(round(amount / 60000.0)))
    return max(1, int(round(amount)))


def oversized_expected(kind: str, runtime_min: int, resolution: str) -> int:
    table = OVERSIZED_TARGET_MBPS["tv" if kind in ("tv", "season") else "movie"]
    mbps = table.get(resolution)
    if not mbps or int(runtime_min or 0) <= 0:
        return 0
    return int(int(runtime_min) * 60 * mbps * 1000000 / 8)


def is_oversized(kind: str, size: int, expected: int) -> bool:
    """Rule D. A file is oversized at twice its target size, with a minimum saving.

    Movies must also be at least 2 GB over the target. A TV episode must be at
    least 0.15 GB over. Watch history and favourite status are ignored.
    """
    size = int(size or 0)
    expected = int(expected or 0)
    if expected <= 0 or size < OVERSIZED_RATIO * expected:
        return False
    saving = size - expected
    if kind in ("tv", "season"):
        return saving >= OVERSIZED_TV_FILE_MIN_SAVING
    return saving >= OVERSIZED_MOVIE_MIN_SAVING


def _norm(title: str) -> str:
    return " ".join((title or "").lower().split())


_EDITION = re.compile(r"\s*\{edition-[^}]*\}\s*", re.I)


def _play_title(title: str) -> str:
    """Title key for plays. A trailing (YYYY) is the year, not part of the name."""
    text = _YEAR_TAIL.sub("", str(title or ""))
    text = _EDITION.sub(" ", text)
    return match.norm_title(text)


def _guid_keys(value: Any) -> List[str]:
    text = str(value or "").strip()
    if not text:
        return []
    keys = [text.lower()]
    for token in match.guid_tokens(text):
        lowered = token.lower()
        if lowered not in keys:
            keys.append(lowered)
    return keys


def _play_id(row: Dict) -> Any:
    if row.get("id") not in (None, ""):
        return ("id", row.get("id"))
    return ("row", row.get("date"), row.get("rating_key"), row.get("user"),
            row.get("media_index"), row.get("title"), row.get("grandparent_title"))


def _take_plays(buckets: List[Optional[List[Dict]]], found: List[Dict], seen: set) -> None:
    for bucket in buckets:
        for row in bucket or []:
            key = _play_id(row)
            if key in seen:
                continue
            seen.add(key)
            found.append(row)


def _watch_payload() -> Dict[str, Any]:
    payload = _optional_payload("plex_watch.json", {}) or {}
    return payload if isinstance(payload, dict) else {}


def _history_duration(plays: List[Dict]) -> int:
    """Average episode length from Tautulli history, in minutes."""
    minutes = [duration_minutes(row.get("duration")) for row in plays or []]
    minutes = [value for value in minutes if value > 0]
    if not minutes:
        return 0
    return int(round(sum(minutes) / float(len(minutes))))


def _disk_bytes(path: str) -> int:
    """Bytes under a library folder, used when Sonarr reports no size."""
    root = os.path.expanduser(str(path or ""))
    if not root or not os.path.isdir(root):
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
    return total


def _alias_keys(rating_key: str, aliases: Dict[str, List[str]]) -> List[str]:
    keys = []
    if rating_key:
        keys.append(str(rating_key))
    for key in aliases.get(str(rating_key) or "", []) or []:
        if str(key) not in keys:
            keys.append(str(key))
    return keys


_WATCH_INDEX_CACHE: Dict[str, Any] = {"key": None, "index": {}}


def _guid_key_index(guid_map: Dict[str, List[str]], item_watch: Dict[str, Dict]) -> Dict[str, List[str]]:
    cache_key = (id(guid_map), id(item_watch), len(guid_map or {}), len(item_watch or {}))
    if _WATCH_INDEX_CACHE.get("key") == cache_key:
        return _WATCH_INDEX_CACHE["index"]
    index: Dict[str, List[str]] = {}
    for key, guids in (guid_map or {}).items():
        kstr = str(key)
        for guid in guids or []:
            for token in _guid_keys(guid):
                bucket = index.setdefault(token, [])
                if kstr not in bucket:
                    bucket.append(kstr)
    for key, row in (item_watch or {}).items():
        kstr = str(key)
        for guid in (row or {}).get("guids") or []:
            for token in _guid_keys(guid):
                bucket = index.setdefault(token, [])
                if kstr not in bucket:
                    bucket.append(kstr)
    _WATCH_INDEX_CACHE["key"] = cache_key
    _WATCH_INDEX_CACHE["index"] = index
    return index


def _watch_keys(rating_key: str, aliases: Dict[str, List[str]], guid_map: Dict[str, List[str]],
                extra: Optional[List[str]], item_watch: Dict[str, Dict],
                guid_index: Optional[Dict[str, List[str]]] = None) -> List[str]:
    """Rating keys whose Plex watch rows belong to this item."""
    keys = _alias_keys(rating_key, aliases)
    seen = set(keys)
    wanted = set()
    for guid in _item_guids(rating_key, aliases, guid_map, extra):
        wanted.update(_guid_keys(guid))
    if wanted:
        index = guid_index if guid_index is not None else _guid_key_index(guid_map, item_watch)
        for token in wanted:
            for key in index.get(token) or ():
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
    return keys


def _item_guids(rating_key: str, aliases: Dict[str, List[str]], guid_map: Dict[str, List[str]],
                extra: Optional[List[str]] = None) -> List[str]:
    found = []
    for key in _alias_keys(rating_key, aliases):
        for guid in guid_map.get(key) or []:
            if guid and guid not in found:
                found.append(guid)
    for guid in extra or []:
        if guid and guid not in found:
            found.append(guid)
    return found


def _movie_guids(movie: Dict) -> List[str]:
    found = []
    if movie.get("tmdbId") not in (None, "", 0, "0"):
        found.append("tmdb://%s" % movie["tmdbId"])
    if movie.get("imdbId") not in (None, "", 0, "0"):
        ident = str(movie["imdbId"]).lower()
        if not ident.startswith("tt"):
            ident = "tt" + ident
        found.append("imdb://%s" % ident)
    return found


def _show_guids(series: Dict) -> List[str]:
    found = []
    if series.get("tvdbId") not in (None, "", 0, "0"):
        found.append("tvdb://%s" % series["tvdbId"])
    if series.get("tmdbId") not in (None, "", 0, "0"):
        found.append("tmdb://%s" % series["tmdbId"])
    if series.get("imdbId") not in (None, "", 0, "0"):
        ident = str(series["imdbId"]).lower()
        if not ident.startswith("tt"):
            ident = "tt" + ident
        found.append("imdb://%s" % ident)
    return found


def _merged_watch(keys: List[str], table: Dict[str, Dict]) -> Dict[str, Any]:
    view_count = 0
    view_rows = 0
    last = None
    partial = False
    for key in keys:
        row = table.get(str(key)) or {}
        view_count += int(row.get("view_count") or 0)
        view_rows += int(row.get("view_rows") or 0)
        seen = parse_ts(row.get("last_viewed_at"))
        if seen and (last is None or seen > last):
            last = seen
        partial = partial or bool(row.get("partial"))
    views = view_count + view_rows
    accounts = []
    seen = set()
    for key in keys:
        for row in (table.get(str(key)) or {}).get("accounts") or []:
            name = str(row.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            accounts.append(row)
    return {
        "view_count": view_count,
        "view_rows": view_rows,
        "last_viewed_at": last,
        "partial": bool(last and views <= 0) or (partial and views <= 0),
        "accounts": accounts,
    }


def _apply_plex_watch(last: Optional[int], play_count: int, watch: Dict[str, Any]
                      ) -> Tuple[Optional[int], int, bool, bool]:
    """Plex view_count or a views row counts as watched. A timestamp alone is partly."""
    views = int(watch.get("view_count") or 0) + int(watch.get("view_rows") or 0)
    seen = parse_ts(watch.get("last_viewed_at"))
    watched = views > 0
    partial = (not watched) and (bool(watch.get("partial")) or seen is not None)
    # The most recent date wins, whether it came from Tautulli or Plex.
    if seen is not None and (last is None or seen > last):
        last = seen
    if watched:
        play_count = max(int(play_count or 0), views)
    return last, play_count, watched, partial


def strip_play_history(view: Dict[str, Any]) -> Dict[str, Any]:
    """Drop per-play rows from a saved view. The detail panel loads them on open."""
    def slim(watchers):
        out = []
        for watcher in watchers or []:
            row = dict(watcher)
            row.pop("history", None)
            out.append(row)
        return out

    for entry in view.get("entries") or []:
        if entry.get("watchers"):
            entry["watchers"] = slim(entry["watchers"])
    for item in view.get("oversized") or []:
        if item.get("watchers"):
            item["watchers"] = slim(item["watchers"])
    from .. import __version__
    view["watch_version"] = WATCH_VERSION
    view["app_version"] = __version__
    return view


def view_has_play_history(view: Optional[Dict[str, Any]]) -> bool:
    if not view:
        return False
    for entry in view.get("entries") or []:
        for watcher in entry.get("watchers") or []:
            if watcher.get("history"):
                return True
    return False


def library_entries() -> List[Dict]:
    view = _RUNTIME.get("view")
    if view and view.get("entries") is not None and _RUNTIME.get("payloads") is None:
        return list(view.get("entries") or [])
    return build_library()["entries"]


def _watched_status(row: Dict) -> int:
    try:
        return int(float(row.get("watched_status") or 0))
    except (TypeError, ValueError):
        return 0


def _percent_value(row: Dict) -> Optional[int]:
    """Percent watched. Prefer Tautulli's percent, then offset or play time."""
    raw = row.get("percent_complete")
    if raw not in (None, ""):
        try:
            return max(0, min(100, int(round(float(raw)))))
        except (TypeError, ValueError):
            pass
    duration = _as_float(row.get("duration"))
    offset = row.get("view_offset")
    if offset in (None, ""):
        offset = row.get("viewOffset")
    played = _as_float(offset)
    if duration and played is not None and duration > 0:
        # Tautulli stores both in milliseconds. A play length in seconds is much smaller.
        if played <= duration * 1.5:
            return max(0, min(100, int(round(100.0 * played / duration))))
    play_duration = _as_float(row.get("play_duration"))
    if duration and play_duration is not None and duration > 0:
        # API play_duration is seconds; local duration is usually milliseconds.
        scale = 1000.0 if duration > 10000 and play_duration < duration / 10 else 1.0
        return max(0, min(100, int(round(100.0 * play_duration * scale / duration))))
    return None


def _as_float(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _complete(row: Dict) -> bool:
    if _watched_status(row) >= 1:
        return True
    percent = _percent_value(row)
    return percent is not None and percent >= 85


def _percent(row: Dict) -> int:
    value = _percent_value(row)
    return 0 if value is None else value


def progress_label(complete: bool, percent: Optional[int], known: bool = True) -> str:
    if complete or (percent is not None and percent >= 85):
        return "Watched"
    if not known or percent is None or percent <= 0:
        return "Started"
    return "Stopped at %d%%" % percent


def _inactive_names() -> set:
    names = set()
    for row in _rows("get_users_table.json"):
        seen = parse_ts(row.get("last_seen"))
        name = row.get("friendly_name") or row.get("username") or ""
        if name and (seen is None or seen < clock() - INACTIVE_DAYS * DAY):
            names.add(name)
    return names


def _torrent_ids() -> set:
    raw = _load("torrents.json") or []
    return set(raw)


def _in_grace(added_ts: int, last_watched_ts: Optional[int] = None) -> bool:
    cutoff = clock() - GRACE_DAYS * DAY
    if int(added_ts or 0) > cutoff:
        return True
    return bool(last_watched_ts) and int(last_watched_ts) > cutoff


def _grace_note(added_ts: int, last_watched_ts: Optional[int] = None) -> str:
    cutoff = clock() - GRACE_DAYS * DAY
    if last_watched_ts and int(last_watched_ts) > cutoff:
        return "Watched in the last 90 days."
    if int(added_ts or 0) > cutoff:
        return "Added less than 90 days ago."
    return ""


def months_idle(basis_ts: int) -> float:
    return round(max(0.0, (clock() - int(basis_ts)) / (MONTH_DAYS * DAY)), 1)


def reclaim_index(reclaim_bytes: int, months: float, favourite: bool, key_user: bool = False) -> int:
    factor = 1.0
    if favourite:
        factor *= 0.5
    if key_user:
        factor *= 0.5
    return int(round((int(reclaim_bytes) / float(GiB)) * float(months) * factor))


def history_start() -> Optional[int]:
    if _RUNTIME.get("history_start_ready"):
        return _RUNTIME.get("history_start")
    dates = [parse_ts(row.get("date")) for row in _rows("get_history.json")]
    dates = [stamp for stamp in dates if stamp]
    value = min(dates) if dates else None
    _RUNTIME["history_start"] = value
    _RUNTIME["history_start_ready"] = True
    return value


def localdb_file_present(path: str) -> bool:
    return localdb.file_present(path)


def season_label(number) -> str:
    try:
        value = int(number or 0)
    except (TypeError, ValueError):
        value = 0
    return "Specials" if value <= 0 else "Season %d" % value


def _tv_inventory() -> Optional[Dict[str, Any]]:
    data = _optional_payload("tv_files.json", None)
    if not isinstance(data, dict) or not (data.get("shows") or data.get("roots")):
        return None
    return data


_TV_INDEX_CACHE: Dict[str, Any] = {"key": None, "by_sid": {}, "by_folder": {}, "roots": []}


def _tv_index(inventory: Dict[str, Any]) -> Tuple[Dict[Any, Dict], Dict[str, Dict], List[str]]:
    shows = inventory.get("shows") or []
    roots_raw = inventory.get("roots") or []
    key = (id(inventory), len(shows), len(roots_raw))
    if _TV_INDEX_CACHE.get("key") == key:
        return _TV_INDEX_CACHE["by_sid"], _TV_INDEX_CACHE["by_folder"], _TV_INDEX_CACHE["roots"]
    by_sid: Dict[Any, Dict] = {}
    by_folder: Dict[str, Dict] = {}
    for show in shows:
        sid = show.get("series_id")
        if sid is not None and sid not in by_sid:
            by_sid[sid] = show
        folder = match.norm_path(show.get("folder") or "")
        if folder and folder not in by_folder:
            by_folder[folder] = show
        by_season: Dict[int, List[int]] = {}
        for row in show.get("files") or []:
            num = _season_number(row)
            acc = by_season.setdefault(num, [0, 0])
            acc[0] += int(row.get("bytes") or 0)
            acc[1] += 1
        show["_season_disk"] = {num: (acc[0], acc[1]) for num, acc in by_season.items()}
    roots = [match.norm_path(root) for root in roots_raw if root]
    _TV_INDEX_CACHE["key"] = key
    _TV_INDEX_CACHE["by_sid"] = by_sid
    _TV_INDEX_CACHE["by_folder"] = by_folder
    _TV_INDEX_CACHE["roots"] = roots
    return by_sid, by_folder, roots


def _tv_show_for(series: Dict) -> Optional[Dict[str, Any]]:
    inventory = _tv_inventory()
    if inventory is None:
        return None
    by_sid, by_folder, roots = _tv_index(inventory)
    sid = series.get("id")
    if sid is not None and sid in by_sid:
        return by_sid[sid]
    folder = match.norm_path(series.get("path") or "")
    if folder and folder in by_folder:
        return by_folder[folder]
    if not roots or not folder or not any(folder == root or folder.startswith(root + os.sep) for root in roots):
        return None
    return {"files": [], "folder": folder, "bytes": 0, "_season_disk": {}}


def _season_number(row: Dict) -> int:
    if row.get("season") is None:
        return 1
    try:
        return int(row.get("season"))
    except (TypeError, ValueError):
        return 1


def _tv_season_disk(series: Dict, number: int) -> Optional[Tuple[int, int]]:
    show = _tv_show_for(series)
    if show is None:
        return None
    cached = show.get("_season_disk")
    if isinstance(cached, dict):
        return cached.get(int(number), (0, 0))
    rows = [row for row in (show.get("files") or []) if _season_number(row) == int(number)]
    return sum(int(row.get("bytes") or 0) for row in rows), len(rows)


def _blank_season(season_id: str, number: int, size: int, files: int, added: int, runtime: int) -> Dict[str, Any]:
    return {
        "id": season_id, "number": number, "bytes": size, "episodes": files,
        "role": "past", "selectable": True, "default": False,
        "new": False, "note": "",
        "last_watched_ts": None, "added_ts": added,
        "torrent": season_id in _torrent_ids(),
        "quality": "", "codec": "",
        "_airing": False, "_plays": 0,
        "_air_from": None, "_air_to": None, "_unaired": 0, "_more_due": False,
        "_resolution": "",
        "_plex_season_duration": None, "_media_res": None,
        "_media_width": None, "_media_height": None,
        "_runtime_min": estimate_runtime("season", runtime * files if runtime > 0 else 0, 0, files or 1),
        "_favourite": False, "_never": True, "_once": False,
        "_watchers": [], "_names": [],
    }


def _add_disk_seasons(series, seasons, added, runtime) -> None:
    show = _tv_show_for(series)
    if show is None:
        return
    have = {int(season.get("number") or 0) for season in seasons}
    numbers = sorted({_season_number(row) for row in (show.get("files") or [])})
    for number in numbers:
        if number in have:
            continue
        size, files = _tv_season_disk(series, number) or (0, 0)
        if size <= 0:
            continue
        seasons.append(_blank_season(
            "season-%s-%s" % (series.get("id"), number), number, size, files, added, runtime))
    seasons.sort(key=lambda season: int(season.get("number") or 0))


def _add_unmanaged_shows(entries, kept, no_poster, torrents) -> None:
    inventory = _tv_inventory()
    if inventory is None:
        return
    managed = {match.norm_path(entry.get("path") or "") for entry in entries if entry.get("kind") == "show"}
    # Paths on entries are home-relative. Compare disk folders from the inventory.
    managed_folders = set()
    for series in _load("sonarr_series.json"):
        folder = match.norm_path(series.get("path") or "")
        if folder:
            managed_folders.add(folder)
    for show in inventory.get("shows") or []:
        folder = match.norm_path(show.get("folder") or "")
        if not folder or folder in managed_folders or show.get("managed"):
            continue
        if int(show.get("bytes") or 0) <= 0:
            continue
        key = str(show.get("rating_key") or "")
        show_id = ("plex-show-%s" % key) if key else ("disk-show-%s" % folder.replace("/", "_")[-32:])
        seasons = []
        numbers = sorted({_season_number(row) for row in (show.get("files") or [])})
        added = clock()
        for number in numbers:
            rows = [row for row in show.get("files") or [] if _season_number(row) == number]
            size = sum(int(row.get("bytes") or 0) for row in rows)
            if size <= 0:
                continue
            seasons.append(_blank_season(
                "season-%s-%s" % (show_id, number), number, size, len(rows), added, 0))
        if not seasons:
            continue
        _assign_roles(seasons, "ended")
        for season in seasons:
            season["default"] = season["role"] == "past" and len(seasons) > 1
            season["tag"] = _season_tag(season)
            season["index"] = reclaim_index(season["bytes"], months_idle(added), False) if season["role"] == "past" else None
            season["months_idle"] = months_idle(added)
        ranked = [season for season in seasons if season.get("index") is not None]
        entries.append({
            "id": show_id, "kind": "show", "title": show.get("title") or os.path.basename(folder),
            "year": int(show.get("year") or 0),
            "bytes": sum(season["bytes"] for season in seasons),
            "reclaim_bytes": sum(season["bytes"] for season in seasons if season.get("default")),
            "status": "ranked" if ranked else "protected",
            "rank": None,
            "index": sum(season["index"] for season in ranked) if ranked else None,
            "months_idle": months_idle(added), "basis": "added", "basis_ts": added,
            "favourite": False, "kept": show_id in kept, "never": True,
            "history_incomplete": False, "history_pending": False,
            "added_ts": added, "added_note": "Oldest episode file",
            "last_watched_ts": None, "torrent": show_id in torrents,
            "notes": ["In Plex, not in Sonarr."] if key else ["On disk, not in Sonarr or Plex."],
            "watchers": [], "manager": "Plex" if key else "", "monitored": False,
            "quality": "", "codec": "", "path": home_path(folder),
            "episodes": sum(season["episodes"] for season in seasons),
            "poster_key": None if show_id in no_poster else show_id,
            "links_src": {"rating_key": key, "alias_keys": [], "torrent": False},
            "show_status": "ended", "size_label": "",
            "seasons": [_public_season(season) for season in seasons],
            "files": [row.get("path") for row in (show.get("files") or []) if row.get("path")],
            "_favourite": False, "_inactive_only": False, "_abandoned": False, "_plays": 0,
            "_active": [],
        })


def favourite_cutoff() -> int:
    """Plays before Tautulli history, or older than three years, do not make a favourite."""
    cutoff = clock() - FAVOURITE_MAX_AGE
    start = history_start()
    if start and start > cutoff:
        return start
    return cutoff


def _recent_plays(plays: List[Dict]) -> List[Dict]:
    cutoff = favourite_cutoff()
    return [row for row in plays if (parse_ts(row.get("date")) or 0) >= cutoff]


def _plex_only_watchers(last: Optional[int], play_count: int, watch: Dict[str, Any],
                        inactive: set) -> List[Dict]:
    """Name a Plex play when an account is known; otherwise Unknown user."""
    if last is None and not play_count:
        return []
    start = history_start()
    before = bool(last is not None and ((start and last < start) or last < clock() - FAVOURITE_MAX_AGE))
    accounts = []
    seen = set()
    for row in watch.get("accounts") or []:
        name = str(row.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        accounts.append(row)
    rows = accounts or [{"name": "Unknown user", "view_count": play_count, "last_viewed_at": last}]
    watchers = []
    for row in rows:
        name = str(row.get("name") or "Unknown user")
        raw_count = row.get("view_count")
        if raw_count in (None, ""):
            raw_count = play_count
        try:
            count = int(raw_count or 0)
        except (TypeError, ValueError):
            count = 0
        when = parse_ts(row.get("last_viewed_at")) or last
        if count == 1:
            played = "Played 1 time"
        elif count > 1:
            played = "Played %d times" % count
        else:
            played = "Watched"
        label = played
        start = history_start()
        note = "From Plex: the last time this person watched it, before detailed history began"
        if start:
            note += " (%s)" % datetime.fromtimestamp(start, timezone.utc).strftime("%B %Y")
        watchers.append({
            "name": name,
            "initial": "?" if name == "Unknown user" else name[:1].upper(),
            "hue": user_hue(name),
            "avatar": _avatar_url(name),
            "inactive": name in inactive,
            "last_watched_ts": when,
            "progress": played,
            "count": count,
            "before_history": before,
            "history_note": note if before else "",
            "history": [{
                "ts": when,
                "episode": None,
                "percent": 100,
                "complete": True,
                "label": label,
            }],
        })
    watchers.sort(key=lambda watcher: (-(watcher["last_watched_ts"] or 0), watcher["name"]))
    return watchers


def _play_stats(plays: List[Dict]) -> Tuple[Optional[int], int, List[str]]:
    last = None  # type: Optional[int]
    names = []
    seen = set()
    count = 0
    for row in plays:
        name = row.get("friendly_name") or row.get("user") or ""
        ts = parse_ts(row.get("date"))
        if not name or ts is None:
            continue
        count += 1
        last = ts if last is None else max(last, ts)
        if name not in seen:
            seen.add(name)
            names.append(name)
    return last, count, names


def _watchers(plays: List[Dict], inactive: set, kind: str) -> List[Dict]:
    grouped = {}  # type: Dict[str, List[Dict]]
    for row in plays:
        name = row.get("friendly_name") or row.get("user") or ""
        ts = parse_ts(row.get("date"))
        if not name or ts is None:
            continue
        grouped.setdefault(name, []).append(row)
    watchers = []
    for name, rows in grouped.items():
        ordered = sorted(rows, key=lambda row: parse_ts(row.get("date")) or 0, reverse=True)
        history = []
        for row in ordered:
            episode = None
            if kind != "movie":
                episode = "S%s E%s" % (row.get("parent_media_index"), row.get("media_index"))
            known = _percent_value(row) is not None
            percent = _percent(row)
            complete = _complete(row)
            history.append({
                "ts": parse_ts(row.get("date")),
                "episode": episode,
                "percent": percent,
                "complete": complete,
                "label": progress_label(complete, percent if known else None, known or complete),
            })
        if kind == "movie":
            count = len(rows)
            if any(item["complete"] for item in history):
                progress = "Watched"
            else:
                known_percents = [item["percent"] for item in history if item["label"] != "Started"]
                if known_percents:
                    progress = progress_label(False, max(known_percents), True)
                else:
                    progress = "Started"
        else:
            reached = set()
            furthest = None  # type: Optional[Tuple[int, int]]
            for row in rows:
                try:
                    season = int(row.get("parent_media_index"))
                    episode_n = int(row.get("media_index"))
                except (TypeError, ValueError):
                    continue
                reached.add((season, episode_n))
                if furthest is None or (season, episode_n) > furthest:
                    furthest = (season, episode_n)
            count = len(reached)
            if furthest is None:
                progress = "Reached S0 E0"
            else:
                progress = "Reached S%d E%d" % furthest
        watchers.append({
            "name": name,
            "initial": name[:1].upper(),
            "hue": user_hue(name),
            "avatar": _avatar_url(name),
            "inactive": name in inactive,
            "last_watched_ts": history[0]["ts"],
            "progress": progress,
            "count": count,
            "history": history,
        })
    watchers.sort(key=lambda watcher: (-watcher["last_watched_ts"], watcher["name"]))
    return watchers


def _favourite_raw(play_count: int, watcher_count: int) -> bool:
    return play_count >= 2 or watcher_count >= 2


def _show_favourite(plays: List[Dict], watcher_count: int) -> bool:
    # Episode plays add up while someone works through a show, so a show counts
    # as a favourite only when two people watched it or an episode was replayed.
    return watcher_count >= 2 or _show_rewatched(plays)


def _notes(grace: bool, favourite: bool, inactive_only: bool, was_favourite: bool,
           abandoned: bool, abandon_episodes: int, protected: bool, kept: bool) -> List[str]:
    notes = []
    if grace:
        notes.append(grace if isinstance(grace, str) else "Added less than 90 days ago.")
    if favourite:
        notes.append("Favourite, so its Deletability is halved.")
    if inactive_only:
        if was_favourite:
            notes.append("The only viewer is inactive, so the favourite rule does not apply.")
        else:
            notes.append("The only viewer has been inactive for six months.")
    if abandoned:
        if abandon_episodes == 1:
            notes.append("Abandoned after 1 episode, so every season counts.")
        else:
            notes.append("Abandoned after %d episodes, so every season counts." % abandon_episodes)
    if protected:
        notes.append("Only the airing and latest seasons are left.")
    if kept:
        notes.append("On the keep list.")
    return notes


def _episode_season_quality() -> Dict[str, Dict[str, Any]]:
    """Derive per-season codec/resolution/quality/H.264 stats from cached Sonarr episode metadata."""
    ep_cache = _optional_payload("sonarr_episodes.json", {}) or {}
    if not isinstance(ep_cache, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for show_id, info in ep_cache.items():
        by_season: Dict[int, List[Dict[str, Any]]] = {}
        for fm in (info or {}).get("file_meta") or []:
            snum = int(fm.get("season") or 0)
            if snum > 0:
                by_season.setdefault(snum, []).append(fm)
        for snum, items in by_season.items():
            codec_bytes: Dict[str, int] = {}
            codec_raw: Dict[str, str] = {}
            res_bytes: Dict[str, int] = {}
            qual_bytes: Dict[str, int] = {}
            h264_bytes = 0
            h264_runtime = 0
            h264_eps = 0
            for fm in items:
                size = max(int(fm.get("bytes") or 0), 1)
                raw_c = str(fm.get("codec") or "").strip()
                fam = codec_family(raw_c) if raw_c else "Unknown"
                if fam != "Unknown":
                    codec_bytes[fam] = codec_bytes.get(fam, 0) + size
                    codec_raw.setdefault(fam, raw_c.upper())
                if fam == "H.264":
                    h264_bytes += int(fm.get("bytes") or 0)
                    h264_eps += 1
                    h264_runtime += oversized_runtime_min(fm.get("runtime"), fm.get("episode_runtime"))
                r = resolution_label(fm.get("resolution"))
                if r:
                    res_bytes[r] = res_bytes.get(r, 0) + size
                q = str(fm.get("quality") or "").strip()
                if q:
                    qual_bytes[q] = qual_bytes.get(q, 0) + size
            dominant_fam = max(codec_bytes, key=codec_bytes.get) if codec_bytes else ""
            row: Dict[str, Any] = {
                "codec": codec_raw.get(dominant_fam, "") if dominant_fam else "",
                "resolution": max(res_bytes, key=res_bytes.get) if res_bytes else "",
                "quality": max(qual_bytes, key=qual_bytes.get) if qual_bytes else "",
            }
            if h264_eps > 0:
                row.update({
                    "h264_bytes": h264_bytes,
                    "h264_runtime_min": h264_runtime,
                    "h264_episodes": h264_eps,
                    "total_episodes": len(items),
                })
            out["season-%s-%s" % (show_id, snum)] = row
    return out


def build_library() -> Dict:
    localdb.reset_file_cache()
    inactive = _inactive_names()
    torrents = _torrent_ids()
    flags = _load("preview_flags.json")
    kept = set(flags.get("kept") or [])
    no_poster = set(flags.get("no_poster") or [])
    season_quality = flags.get("season_quality") or {}
    ep_season_quality = _episode_season_quality()
    history_incomplete = bool(flags.get("history_incomplete"))
    history = _rows("get_history.json")
    watch_payload = _watch_payload()
    aliases = watch_payload.get("aliases") or {}
    guid_map = watch_payload.get("guids") or {}
    item_watch = watch_payload.get("items") or {}
    season_watch = watch_payload.get("seasons") or {}
    guid_index = _guid_key_index(guid_map, item_watch)
    season_overrides = _optional_payload("season_overrides.json", {}) or {}
    if not isinstance(season_overrides, dict):
        season_overrides = {}

    movie_plays = {}  # type: Dict[str, List[Dict]]
    show_plays = {}  # type: Dict[str, List[Dict]]
    movie_plays_by_key = {}  # type: Dict[str, List[Dict]]
    show_plays_by_key = {}  # type: Dict[str, List[Dict]]
    movie_plays_by_guid = {}  # type: Dict[str, List[Dict]]
    show_plays_by_guid = {}  # type: Dict[str, List[Dict]]
    for row in history:
        if row.get("media_type") == "movie":
            title = _play_title(row.get("title") or "")
            year = str(row.get("year") or "")
            movie_plays.setdefault(title + "|" + year, []).append(row)
            if not year:
                movie_plays.setdefault(title + "|", []).append(row)
            rating_key = str(row.get("rating_key") or "")
            if rating_key:
                movie_plays_by_key.setdefault(rating_key, []).append(row)
            for token in _guid_keys(row.get("guid")):
                movie_plays_by_guid.setdefault(token, []).append(row)
            for field, prefix in (("tmdb_id", "tmdb://"), ("imdb_id", "imdb://"),
                                  ("tmdbId", "tmdb://"), ("imdbId", "imdb://")):
                ident = row.get(field)
                if ident not in (None, "", 0, "0"):
                    for token in _guid_keys(prefix + str(ident)):
                        movie_plays_by_guid.setdefault(token, []).append(row)
        elif row.get("media_type") == "episode":
            show = _play_title(row.get("grandparent_title") or "")
            show_plays.setdefault(show, []).append(row)
            show_key = str(row.get("grandparent_rating_key") or "")
            if show_key:
                show_plays_by_key.setdefault(show_key, []).append(row)
            for token in _guid_keys(row.get("grandparent_guid") or row.get("guid")):
                show_plays_by_guid.setdefault(token, []).append(row)

    def movie_plays_for(title, year, plex_key, extra_guids):
        found = []
        seen = set()
        keys = _alias_keys(plex_key, aliases)
        _take_plays([movie_plays_by_key.get(key) for key in keys], found, seen)
        guids = _item_guids(plex_key, aliases, guid_map, extra_guids)
        guid_buckets = []
        for guid in guids:
            for token in _guid_keys(guid):
                guid_buckets.append(movie_plays_by_guid.get(token))
        _take_plays(guid_buckets, found, seen)
        # A watch stored under an older rating key still belongs to this film.
        bare = _play_title(title)
        year_text = str(year or "")
        _take_plays([
            movie_plays.get(bare + "|" + year_text),
            movie_plays.get(bare + "|") if not year_text else None,
        ], found, seen)
        if year_text.isdigit():
            year_n = int(year_text)
            _take_plays([
                movie_plays.get(bare + "|" + str(year_n - 1)),
                movie_plays.get(bare + "|" + str(year_n + 1)),
                movie_plays.get(bare + "|"),
            ], found, seen)
        return found

    def show_plays_for(title, plex_key, extra_guids):
        found = []
        seen = set()
        keys = _alias_keys(plex_key, aliases)
        _take_plays([show_plays_by_key.get(key) for key in keys], found, seen)
        guids = _item_guids(plex_key, aliases, guid_map, extra_guids)
        guid_buckets = []
        for guid in guids:
            for token in _guid_keys(guid):
                guid_buckets.append(show_plays_by_guid.get(token))
        _take_plays(guid_buckets, found, seen)
        _take_plays([show_plays.get(_play_title(title))], found, seen)
        return found

    movie_media = {_norm(r["title"]) + "|" + str(r.get("year") or ""): r
                   for r in _rows("get_library_media_info_movies.json")}
    movie_media_by_key = {str(r.get("rating_key")): r
                          for r in _rows("get_library_media_info_movies.json") if r.get("rating_key")}
    show_media = {_norm(r["title"]): r for r in _rows("get_library_media_info_shows.json")}
    show_media_by_key = {str(r.get("rating_key")): r
                         for r in _rows("get_library_media_info_shows.json") if r.get("rating_key")}
    show_key_title = {str(r["rating_key"]): r["title"]
                      for r in _rows("get_library_media_info_shows.json")}
    season_media = {}
    season_media_by_key = {}
    for row in _rows("get_library_media_info_seasons.json"):
        show = show_key_title.get(str(row.get("parent_rating_key") or ""), "")
        season_media[_norm(show) + "|" + str(row.get("media_index") or "")] = row
        if show:
            season_media[_play_title(show) + "|" + str(row.get("media_index") or "")] = row
        parent = str(row.get("parent_rating_key") or "")
        if parent:
            season_media_by_key[parent + "|" + str(row.get("media_index") or "")] = row

    entries = []
    oversized_src = []

    for movie in _load("radarr_movies.json"):
        if not movie.get("hasFile"):
            continue
        movie_path = str((movie.get("movieFile") or {}).get("path") or movie.get("path") or "")
        if movie_path and os.path.isabs(movie_path) and not localdb_file_present(movie_path):
            continue
        key = _norm(movie["title"]) + "|" + str(movie.get("year") or "")
        plex_key = str(movie.get("_plex_key") or "")
        media = movie_media_by_key.get(plex_key) or movie_media.get(key) or {}
        file_info = movie.get("movieFile") or {}
        quality = ((file_info.get("quality") or {}).get("quality")) or {}
        media_info = file_info.get("mediaInfo") or {}
        item_id = "movie-%s" % movie["id"]
        res = resolution_label(quality.get("resolution") or media.get("video_resolution")
                               or media_info.get("resolution"))
        plays = movie_plays_for(movie["title"], movie.get("year"), plex_key, _movie_guids(movie))
        last, play_count, names = _play_stats(plays)
        if last is None:
            last = parse_ts(media.get("last_played"))
            play_count = int(media.get("play_count") or play_count or 0)
        plex_seen = _merged_watch(
            _watch_keys(plex_key, aliases, guid_map, _movie_guids(movie), item_watch, guid_index=guid_index), item_watch)
        last, play_count, plex_watched, plex_partial = _apply_plex_watch(last, play_count, plex_seen)
        watchers = _watchers(plays, inactive, "movie")
        if not watchers and (last is not None or play_count):
            watchers = _plex_only_watchers(last, play_count, plex_seen, inactive)
        added = (parse_ts(file_info.get("dateAdded")) or parse_ts(media.get("added_at"))
                 or parse_ts(movie.get("added")) or clock())
        size = int(file_info.get("size") or movie.get("sizeOnDisk") or 0)
        disk_size = localdb.existing_bytes([movie_path] if movie_path else [])
        if disk_size is not None:
            size = disk_size
        if size <= 0:
            continue
        runtime = estimate_runtime(
            "movie", movie.get("runtime"),
            media.get("duration") or media.get("runtime"))
        never = last is None and not plex_watched and not watchers
        recent = _recent_plays(plays)
        recent_watchers = _watchers(recent, inactive, "movie")
        inactive_only = bool(watchers) and all(w["inactive"] for w in watchers)
        was_favourite = _favourite_raw(len(recent), len(recent_watchers))
        if not recent and last is not None and last >= favourite_cutoff() and play_count >= 2:
            was_favourite = True
        favourite = was_favourite and not inactive_only
        grace = _in_grace(added, last)
        is_kept = item_id in kept
        status = "new" if grace else "ranked"
        reclaim = 0 if grace else size
        if last is None:
            basis, basis_ts = "added", added
        else:
            basis, basis_ts = "watched", int(last)
        idle = months_idle(basis_ts)
        index = reclaim_index(reclaim, idle, favourite) if status == "ranked" else None
        torrent = item_id in torrents
        entry = {
            "id": item_id, "kind": "movie", "title": movie["title"],
            "year": int(movie.get("year") or 0), "bytes": size,
            "reclaim_bytes": reclaim, "status": status, "rank": None,
            "index": index, "months_idle": idle, "basis": basis, "basis_ts": basis_ts,
            "favourite": favourite, "kept": is_kept, "never": never,
            "history_incomplete": False,
            "history_pending": not watchers and last is not None,
            "added_ts": added, "last_watched_ts": last, "torrent": torrent,
            "notes": _notes(_grace_note(added, last) if grace else False, favourite, inactive_only, was_favourite,
                            False, 0, False, is_kept) + (
                                ["Partly watched in Plex."] if plex_partial and not plays else []),
            "watchers": watchers,
            "manager": "Radarr", "monitored": bool(movie.get("monitored")),
            "quality": tidy_quality(quality_label(quality, res)),
            "codec": str(media_info.get("videoCodec") or media.get("video_codec") or "").upper(),
            "path": home_path(movie.get("path") or ""), "episodes": None,
            "poster_key": None if item_id in no_poster else item_id,
            "links_src": {
                "tmdb": movie.get("tmdbId"),
                "rating_key": plex_key or media.get("rating_key"),
                "alias_keys": _alias_keys(plex_key or str(media.get("rating_key") or ""), aliases),
                "torrent": torrent,
            },
            "_runtime_min": runtime, "_resolution": res,
            "_plays": play_count, "_favourite": favourite,
            "_inactive_only": inactive_only,
            "_file_path": movie_path,
            "_file_runtime": media_info.get("runTime"),
            "_plex_duration": media.get("duration"),
            "_manager_runtime": movie.get("runtime"),
            "_quality_resolution": quality.get("resolution"),
            "_plex_width": media.get("width") or file_info.get("width"),
            "_plex_height": media.get("height") or quality.get("resolution"),
            "_hdr": _hdr_label(media_info),
            "_sample": _sample_path(movie_path),
        }
        entries.append(entry)
        oversized_src.append(entry)

    for series in _load("sonarr_series.json"):
        show_id = "show-%s" % series["id"]
        title = series["title"]
        plex_key = str(series.get("_plex_key") or "")
        plays = show_plays_for(title, plex_key, _show_guids(series))
        last, play_count, _names = _play_stats(plays)
        watchers = _watchers(plays, inactive, "show")
        show_status = "continuing" if series.get("status") == "continuing" else "ended"
        media_show = show_media_by_key.get(plex_key) or show_media.get(_play_title(title)) or show_media.get(_norm(title)) or {}
        if last is None:
            last = parse_ts(media_show.get("last_played"))
            play_count = int(media_show.get("play_count") or play_count or 0)
        show_watch_keys = _watch_keys(plex_key, aliases, guid_map, _show_guids(series), item_watch, guid_index=guid_index)
        plex_seen = _merged_watch(show_watch_keys, item_watch)
        last, play_count, plex_watched, plex_partial = _apply_plex_watch(last, play_count, plex_seen)
        if not watchers and (last is not None or play_count):
            watchers = _plex_only_watchers(last, play_count, plex_seen, inactive)
        added_show = (parse_ts(media_show.get("file_added")) or parse_ts(media_show.get("added_at"))
                      or parse_ts(series.get("added")) or clock())
        never = last is None and not plex_watched and not watchers
        inactive_only = bool(watchers) and all(w["inactive"] for w in watchers)
        recent = _recent_plays(plays)
        was_favourite = _show_favourite(recent, len(_watchers(recent, inactive, "show")))
        favourite = was_favourite and not inactive_only
        active_viewers = _active_viewers(plays, inactive)
        seasons = []
        runtime = int(series.get("runtime") or 0)
        for season in series.get("seasons") or []:
            stats = season.get("statistics") or {}
            files = int(stats.get("episodeFileCount") or 0)
            size = int(stats.get("sizeOnDisk") or 0)
            number = int(season.get("seasonNumber") or 0)
            media = (season_media_by_key.get(plex_key + "|" + str(number))
                     or season_media.get(_norm(title) + "|" + str(number))
                     or season_media.get(_play_title(title) + "|" + str(number)) or {})
            plex_season_duration = media.get("duration")
            if size <= 0:
                size = int(media.get("file_size") or media.get("size") or 0)
            if files <= 0 and size > 0:
                files = int(media.get("episode_count") or media.get("files") or 0) or 1
            disk = _tv_season_disk(series, number)
            if disk is not None:
                size, files = disk
            if number < 0 or (files <= 0 and size <= 0):
                continue
            season_id = "season-%s-%s" % (series["id"], number)
            qinfo = season_quality.get(season_id) or {}
            ep_q = ep_season_quality.get(season_id) or {}
            res = resolution_label(qinfo.get("resolution") or ep_q.get("resolution") or media.get("video_resolution"))
            s_codec = qinfo.get("codec") or ep_q.get("codec") or ""
            s_quality = qinfo.get("quality") or ep_q.get("quality") or (("Web %s" % res) if res else "")
            h264_bytes = int(qinfo.get("h264_bytes") or ep_q.get("h264_bytes") or 0)
            h264_rt = int(qinfo.get("h264_runtime_min") or ep_q.get("h264_runtime_min") or 0)
            h264_eps = int(qinfo.get("h264_episodes") or ep_q.get("h264_episodes") or 0)
            total_eps = int(qinfo.get("total_episodes") or ep_q.get("total_episodes") or 0)
            s_plays = [row for row in plays if str(row.get("parent_media_index") or "") == str(number)]
            if not media.get("duration"):
                media = dict(media)
                media["duration"] = _history_duration(s_plays)
            s_last, s_count, s_names = _play_stats(s_plays)
            season_seen = {}
            for key in show_watch_keys:
                row = season_watch.get(key + "|" + str(number))
                if row:
                    season_seen = _merged_watch([key + "|" + str(number)], {key + "|" + str(number): row})
                    if int(season_seen.get("view_count") or 0) + int(season_seen.get("view_rows") or 0) > 0 or season_seen.get("last_viewed_at"):
                        break
            s_last, s_count, s_watched, _s_partial = _apply_plex_watch(s_last, s_count, season_seen)
            s_watchers = _watchers(s_plays, inactive, "show")
            added = parse_ts(media.get("added_at")) or added_show
            air = _season_air(series.get("id"), number, stats, series.get("year"))
            airing = air["airing"]
            s_inactive = bool(s_watchers) and all(w["inactive"] for w in s_watchers)
            s_favourite = _show_favourite(s_plays, len(s_watchers)) and not s_inactive
            seasons.append({
                "id": season_id, "number": number, "bytes": size, "episodes": files,
                "role": "past", "selectable": True, "default": False,
                "new": _in_grace(added, s_last), "note": "",
                "last_watched_ts": s_last, "added_ts": added,
                "torrent": season_id in torrents,
                "quality": tidy_quality(s_quality),
                "codec": s_codec,
                "_h264_bytes": h264_bytes,
                "_h264_runtime_min": h264_rt,
                "_h264_episodes": h264_eps,
                "_total_episodes": total_eps,
                "_airing": airing, "_plays": s_count, "_resolution": res,
                "_plex_season_duration": plex_season_duration,
                "_media_res": media.get("video_resolution"),
                "_media_width": media.get("width"),
                "_media_height": media.get("height"),
                "_air_from": air["first"], "_air_to": air["last"],
                "_unaired": air["unaired"], "_more_due": air["more_due"],
                "_runtime_min": estimate_runtime(
                    "season", runtime * files if runtime > 0 else 0,
                    media.get("duration") or _history_duration(s_plays),
                    files or 1),
                "_favourite": s_favourite,
                "_never": s_last is None and not s_watched,
                "_once": (s_last is not None and len(s_watchers) == 1
                          and not _show_rewatched(s_plays)),
                "_watchers": s_watchers,
                "_names": s_names,
            })

        if not seasons:
            seen_seasons = set()
            candidates = []
            for key, media in list(season_media_by_key.items()) + list(season_media.items()):
                parent = str(media.get("parent_rating_key") or "")
                title_hit = key.startswith(_norm(title) + "|") or key.startswith(_play_title(title) + "|")
                key_hit = bool(plex_key) and key.startswith(plex_key + "|")
                if not title_hit and not key_hit:
                    continue
                if plex_key and parent and parent != plex_key and parent not in _alias_keys(plex_key, aliases):
                    continue
                candidates.append(media)
            for media in candidates:
                try:
                    number = int(media.get("media_index") or 0)
                except (TypeError, ValueError):
                    number = 0
                if number in seen_seasons:
                    continue
                seen_seasons.add(number)
                size = int(media.get("file_size") or media.get("size") or 0)
                disk = _tv_season_disk(series, number)
                if disk is not None:
                    size, files = disk
                else:
                    files = int(media.get("episode_count") or 0) or 1
                if number < 0 or size <= 0:
                    continue
                seasons.append({
                    "id": "season-%s-%s" % (series["id"], number),
                    "number": number, "bytes": size, "episodes": files,
                    "role": "past", "selectable": True, "default": False,
                    "new": False, "note": "",
                    "last_watched_ts": None, "added_ts": added_show,
                    "torrent": False,
                    "quality": tidy_quality("Web %s" % resolution_label(media.get("video_resolution"))),
                    "codec": str(media.get("video_codec") or "").upper(),
                    "_airing": False, "_plays": 0,
                    "_air_from": None, "_air_to": None, "_unaired": 0, "_more_due": False,
                    "_resolution": resolution_label(media.get("video_resolution")),
                    "_plex_season_duration": media.get("duration"),
                    "_media_res": media.get("video_resolution"),
                    "_media_width": media.get("width"),
                    "_media_height": media.get("height"),
                    "_runtime_min": estimate_runtime(
                        "season", runtime * files if runtime > 0 else 0,
                        media.get("duration"), files),
                    "_favourite": False, "_never": True, "_once": False,
                    "_watchers": [], "_names": [],
                })

        _add_disk_seasons(series, seasons, added_show, runtime)
        show_bytes = sum(s["bytes"] for s in seasons)
        disk_show = _tv_show_for(series)
        if disk_show is None:
            if show_bytes <= 0:
                show_bytes = int((series.get("statistics") or {}).get("sizeOnDisk") or 0)
            if show_bytes <= 0:
                show_bytes = int(media_show.get("file_size") or media_show.get("size") or 0)
            if show_bytes <= 0:
                show_bytes = _disk_bytes(series.get("path") or "")
        if not seasons and show_bytes <= 0 and not plex_key:
            continue
        if show_bytes and seasons and sum(s["bytes"] for s in seasons) <= 0:
            seasons[-1]["bytes"] = show_bytes
        size_note = ""
        size_label = ""
        if show_bytes <= 0:
            size_note = "No files on disk"
            size_label = "No files on disk"
        on_disk_episodes = sum(s["episodes"] for s in seasons)
        abandoned = _abandoned(plays, last, on_disk_episodes)
        abandon_episodes = _abandon_count(plays) if abandoned else 0
        _assign_roles(seasons, show_status, override=season_overrides.get(show_id))
        is_kept = show_id in kept
        only_season = len(seasons) == 1
        for season in seasons:
            season["selectable"] = True
            season["default"] = (
                season["role"] == "past" and not season["new"] and not only_season
            )
            season["note"] = _season_note(season, active_viewers)
            season["tag"] = _season_tag(season)
            season["air_label"] = _air_label(season.get("_air_from"), season.get("_air_to"))
            if season["role"] == "past" and not season["new"] and season["bytes"] > 0:
                basis_ts = season["last_watched_ts"] or season["added_ts"]
                season["index"] = reclaim_index(
                    season["bytes"], months_idle(basis_ts),
                    bool(season.get("_favourite") or favourite))
                season["months_idle"] = months_idle(basis_ts)
            else:
                season["index"] = None
                season["months_idle"] = 0
            if season["new"] and season.get("last_watched_ts") and int(season["last_watched_ts"]) > clock() - GRACE_DAYS * DAY:
                season["note"] = "Watched in the last 90 days"
            oversized_src.append({
                "id": season["id"], "kind": "season", "title": title,
                "subtitle": season_label(season["number"]),
                "year": int(series.get("year") or 0), "bytes": season["bytes"],
                "quality": season["quality"],
                "never": season["_never"], "_plays": season["_plays"],
                "_once": season["_once"],
                "_favourite": season["_favourite"] or favourite,
                "watchers": season["_watchers"],
                "torrent": season["torrent"],
                "poster_key": None if show_id in no_poster else show_id,
                "links_src": {
                    "slug": series.get("titleSlug"),
                    "rating_key": plex_key or media_show.get("rating_key"),
                    "torrent": season["torrent"],
                },
                "_runtime_min": season["_runtime_min"],
                "_resolution": season["_resolution"],
                "_fallback_runtime": (
                    runtime * int(season.get("episodes") or 0)
                    if runtime > 0 and int(season.get("episodes") or 0) > 0
                    else oversized_runtime_min(season.get("_plex_season_duration"))
                ),
                "_fallback_resolution": oversized_resolution(
                    season.get("_resolution") or season.get("_media_res"),
                    season.get("_media_width"), season.get("_media_height"), ""),
                "summary": "",
                "codec": season.get("codec") or "",
                "episodes": season["episodes"],
                "last_watched_ts": season["last_watched_ts"],
            })

        default_seasons = [s for s in seasons if s["default"]]
        past_seasons = [s for s in seasons if s["role"] == "past"]
        default_bytes = sum(s["bytes"] for s in default_seasons)
        if default_bytes > 0:
            status = "ranked"
        elif past_seasons and all(s["new"] for s in past_seasons):
            status = "new"
        else:
            status = "protected"
        reclaim = default_bytes
        ranked_seasons = [s for s in seasons if s.get("index") is not None]
        if ranked_seasons:
            top = max(ranked_seasons, key=lambda s: (s["index"], s["bytes"]))
            basis_ts = top["last_watched_ts"] or top["added_ts"]
            basis = "watched" if top["last_watched_ts"] else "added"
        elif default_seasons:
            watched = [s["last_watched_ts"] for s in default_seasons if s["last_watched_ts"]]
            if watched:
                basis, basis_ts = "watched", max(watched)
            else:
                basis, basis_ts = "added", max(s["added_ts"] for s in default_seasons)
        elif last is None:
            basis, basis_ts = "added", min([s["added_ts"] for s in seasons] or [added_show])
        else:
            basis, basis_ts = "watched", int(last)
        idle = months_idle(basis_ts)
        # A show scores the past seasons it would free. Airing and latest stay out.
        # Each season uses the same GB × months formula as a movie, so a season
        # and a movie of similar size and staleness land on the same number.
        index = sum(s["index"] for s in ranked_seasons) if status == "ranked" and ranked_seasons else None
        torrent = any(s["torrent"] for s in seasons)
        grace_note = False
        if status == "new":
            recent_watch = max([s["last_watched_ts"] or 0 for s in past_seasons] or [0])
            grace_note = _grace_note(min([s["added_ts"] for s in past_seasons] or [added_show]), recent_watch or None) or True
        entry = {
            "id": show_id, "kind": "show", "title": title,
            "year": int(series.get("year") or 0),
            "bytes": show_bytes,
            "reclaim_bytes": reclaim, "status": status, "rank": None,
            "index": index, "months_idle": idle, "basis": basis, "basis_ts": basis_ts,
            "favourite": favourite, "kept": is_kept, "never": never,
            "history_incomplete": False,
            "history_pending": not watchers and last is not None,
            "added_ts": parse_ts(media_show.get("file_added")) or min([s["added_ts"] for s in seasons] or [added_show]),
            "added_note": "Oldest episode file",
            "last_watched_ts": last, "torrent": torrent,
            "notes": _notes(grace_note, favourite, inactive_only, was_favourite,
                            abandoned, abandon_episodes, status == "protected", is_kept) + (
                                ["Partly watched in Plex."] if plex_partial and not plays else []) + (
                                [size_note] if size_note else []),
            "watchers": watchers,
            "manager": "Sonarr", "monitored": bool(series.get("monitored")),
            "quality": seasons[0]["quality"] if seasons else "",
            "codec": "",
            "path": home_path(series.get("path") or ""),
            "episodes": sum(s["episodes"] for s in seasons),
            "poster_key": None if show_id in no_poster else show_id,
            "links_src": {
                "slug": series.get("titleSlug"),
                "rating_key": plex_key or media_show.get("rating_key"),
                "alias_keys": _alias_keys(plex_key or str(media_show.get("rating_key") or ""), aliases),
                "torrent": torrent,
            },
            "show_status": show_status,
            "size_label": size_label,
            "seasons": [_public_season(s) for s in seasons],
            "_favourite": favourite, "_inactive_only": inactive_only,
            "_abandoned": abandoned, "_plays": play_count,
            "_active": [v["name"] for v in active_viewers],
        }
        entries.append(entry)

    _add_unmanaged_shows(entries, kept, no_poster, torrents)

    for movie in _optional_rows("plex_movies.json"):
        item_id = str(movie.get("id") or "")
        if not item_id:
            continue
        plex_key = str(movie.get("rating_key") or "")
        plays = movie_plays_for(movie.get("title") or "", movie.get("year"), plex_key, list(movie.get("guids") or []))
        last, play_count, _names = _play_stats(plays)
        plex_seen = _merged_watch(
            _watch_keys(plex_key, aliases, guid_map, list(movie.get("guids") or []), item_watch, guid_index=guid_index),
            item_watch)
        last, play_count, plex_watched, _plex_partial = _apply_plex_watch(last, play_count, plex_seen)
        watchers = _watchers(plays, inactive, "movie")
        if not watchers and (last is not None or play_count):
            watchers = _plex_only_watchers(last, play_count, plex_seen, inactive)
        added = parse_ts(movie.get("added_at")) or clock()
        size = int(movie.get("bytes") or 0)
        files = [path for path in (movie.get("files") or []) if path]
        disk_size = localdb.existing_bytes(files)
        if disk_size is not None:
            size = disk_size
            files = localdb.present_files(files)
        if size <= 0 or ("files" in movie and not files):
            continue
        never = last is None and not plex_watched and not watchers
        grace = _in_grace(added, last)
        status = "new" if grace else "ranked"
        reclaim = 0 if grace else size
        basis, basis_ts = ("watched", int(last)) if last is not None else ("added", added)
        idle = months_idle(basis_ts)
        entries.append({
            "id": item_id, "kind": "movie", "title": movie.get("title") or "Untitled",
            "year": int(movie.get("year") or 0), "bytes": size,
            "reclaim_bytes": reclaim, "status": status, "rank": None,
            "index": reclaim_index(reclaim, idle, False) if status == "ranked" else None,
            "months_idle": idle, "basis": basis, "basis_ts": basis_ts,
            "favourite": False, "kept": item_id in kept, "never": never,
            "history_incomplete": False, "history_pending": False,
            "added_ts": added, "last_watched_ts": last, "torrent": False,
            "notes": ((["Second copy of a film already on the list."] if movie.get("second_copy")
                       else ["On disk, not in Radarr or Plex."] if movie.get("disk_only")
                       else ["In Plex, not in Radarr."])
                      + ([_grace_note(added, last)] if grace else [])),
            "watchers": watchers, "manager": "Plex", "monitored": False,
            "quality": "", "codec": "", "path": home_path(movie.get("path") or ""),
            "episodes": None,
            "poster_key": None if item_id in no_poster else item_id,
            "links_src": {
                "rating_key": plex_key,
                "alias_keys": _alias_keys(plex_key, aliases),
                "torrent": False,
            },
            "files": list(movie.get("files") or []),
            "section_id": movie.get("section_id") or "",
            "guids": list(movie.get("guids") or []),
            "_runtime_min": estimate_runtime(
                "movie", 0, movie.get("duration") or movie.get("runtime")),
            "_resolution": resolution_label(movie.get("resolution") or "") if (
                movie.get("resolution") or movie.get("bytes")) else "",
            "_plays": play_count, "_favourite": False, "_inactive_only": False,
        })

    _attach_attrs(entries)
    ranked = [e for e in entries if e["status"] == "ranked"]
    ranked.sort(key=lambda e: (-(e["index"] or 0), e["id"]))
    for number, entry in enumerate(ranked, 1):
        entry["rank"] = number
    others = [e for e in entries if e["status"] != "ranked"]
    others.sort(key=lambda e: (-e["bytes"], e["id"]))
    return {"entries": ranked + others, "oversized_src": oversized_src}


def _show_rewatched(plays: List[Dict]) -> bool:
    seen = {}  # type: Dict[str, set]
    for row in plays:
        name = row.get("friendly_name") or row.get("user") or ""
        key = "%s|%s" % (row.get("parent_media_index"), row.get("media_index"))
        bucket = seen.setdefault(name, set())
        if key in bucket:
            return True
        bucket.add(key)
    return False


def _abandon_count(plays: List[Dict]) -> int:
    episodes = set()
    for row in plays:
        episodes.add("%s|%s" % (row.get("parent_media_index"), row.get("media_index")))
    return len(episodes)


def _abandoned(plays: List[Dict], last: Optional[int], on_disk_episodes: int) -> bool:
    if not plays or last is None:
        return False
    if last > clock() - ABANDON_DAYS * DAY:
        return False
    episodes = set()
    for row in plays:
        episodes.add("%s|%s" % (row.get("parent_media_index"), row.get("media_index")))
    if on_disk_episodes and len(episodes) >= on_disk_episodes:
        return False
    return 0 < len(episodes) <= 3


def _active_viewers(plays: List[Dict], inactive: set) -> List[Dict]:
    latest = {}  # type: Dict[str, Dict]
    for row in plays:
        name = row.get("friendly_name") or row.get("user") or ""
        ts = parse_ts(row.get("date")) or 0
        if not name or name in inactive:
            continue
        if ts < clock() - ACTIVE_DAYS * DAY:
            continue
        try:
            season = int(row.get("parent_media_index"))
            episode = int(row.get("media_index"))
        except (TypeError, ValueError):
            continue
        slot = latest.get(name)
        if slot is None or (season, episode, ts) >= (slot["season"], slot["episode"], slot["ts"]):
            latest[name] = {
                "name": name, "season": season, "episode": episode, "ts": ts,
                "complete": _complete(row),
            }
    out = []
    by_user_season = {}  # type: Dict[str, Dict[int, set]]
    completed = {}  # type: Dict[str, Dict[int, set]]
    for row in plays:
        name = row.get("friendly_name") or row.get("user") or ""
        if name not in latest:
            continue
        try:
            season = int(row.get("parent_media_index"))
            episode = int(row.get("media_index"))
        except (TypeError, ValueError):
            continue
        by_user_season.setdefault(name, {}).setdefault(season, set()).add(episode)
        if _complete(row):
            completed.setdefault(name, {}).setdefault(season, set()).add(episode)
    for name, slot in latest.items():
        out.append({
            "name": name, "season": slot["season"],
            "episodes": by_user_season.get(name, {}).get(slot["season"], set()),
            "completed": completed.get(name, {}).get(slot["season"], set()),
        })
    return out


AIRING_RECENT_DAYS = 14


def _season_air(series_id, number, stats, year) -> Dict[str, Any]:
    """Air-date range and whether this season is still arriving."""
    cache = _optional_payload("sonarr_episodes.json", {}) or {}
    rows = ((cache.get(str(series_id)) or {}).get("seasons") or {}).get(str(number)) or {}
    first = parse_ts(rows.get("first")) if rows else None
    last = parse_ts(rows.get("last")) if rows else None
    unaired = int(rows.get("unaired") or 0) if rows else 0
    more_due = bool(rows.get("more_due")) if rows else False
    if not rows:
        prev = parse_ts(stats.get("previousAiring"))
        nxt = parse_ts(stats.get("nextAiring"))
        last = prev
        first = prev
        if stats.get("episodeCount") is not None and stats.get("totalEpisodeCount") is not None:
            unaired = max(0, int(stats.get("totalEpisodeCount") or 0) - int(stats.get("episodeCount") or 0))
        more_due = bool(nxt) or unaired > 0
        if not first and year:
            # Fixture seasons have no episode list. Place them a year apart from the premiere.
            try:
                start = int(datetime(int(year) + max(0, int(number) - 1), 9, 1, tzinfo=timezone.utc).timestamp())
            except (TypeError, ValueError):
                start = None
            first = start
            # A fixture season has one premiere date. Treat it as running into the next spring.
            try:
                last = int(datetime(int(year) + max(0, int(number) - 1) + 1, 5, 1, tzinfo=timezone.utc).timestamp())
            except (TypeError, ValueError):
                last = start
    airing = bool(unaired) or bool(stats.get("nextAiring")) or (
        last is not None and clock() - int(last) <= AIRING_RECENT_DAYS * DAY and more_due)
    return {"first": first, "last": last, "unaired": unaired, "more_due": more_due, "airing": airing}


def _air_label(first, last) -> str:
    def year_of(ts):
        if not ts:
            return ""
        return str(datetime.fromtimestamp(int(ts), timezone.utc).year)
    start, end = year_of(first), year_of(last)
    if start and end and start != end:
        if int(end) == int(start) + 1:
            return "%s–%s" % (start, end[2:])
        return "%s–%s" % (start, end)
    return start or end


def _assign_roles(seasons: List[Dict], show_status: str, override: Any = None) -> None:
    """Protect the airing season and the latest fully aired season. The rest are past."""
    if not seasons:
        return
    override_num = None
    if override not in (None, "", False):
        try:
            parsed = int(override)
            if parsed > 0:
                override_num = parsed
        except (TypeError, ValueError):
            override_num = None
    continuing = show_status != "ended"
    for season in seasons:
        season["_airing"] = bool(season.get("_airing")) and continuing
    if override_num is not None and any(int(s.get("number") or 0) == override_num for s in seasons):
        for season in seasons:
            num = int(season.get("number") or 0)
            if num <= 0 or num < override_num:
                season["role"] = "past"
                if num <= 0:
                    season["_airing"] = False
            elif season.get("_airing"):
                season["role"] = "airing"
            elif num == override_num:
                season["role"] = "latest"
            else:
                season["role"] = "airing" if continuing else "latest"
        return
    aired = [season for season in seasons if not season.get("_airing") and int(season.get("number") or 0) > 0]
    if any(season.get("_airing") for season in seasons):
        latest = max((season["number"] for season in aired), default=-1)
    else:
        numbered = [season["number"] for season in seasons if int(season.get("number") or 0) > 0]
        latest = max(numbered) if numbered else -1
    for season in seasons:
        if int(season.get("number") or 0) <= 0:
            season["role"] = "past"
            season["_airing"] = False
        elif season.get("_airing"):
            season["role"] = "airing"
        elif season["number"] == latest:
            season["role"] = "latest"
        else:
            season["role"] = "past"


def _season_tag(season: Dict) -> str:
    if season.get("role") == "airing":
        return "Airing"
    if season.get("role") == "latest":
        return "Latest"
    return ""


def _season_note(season: Dict, active: List[Dict]) -> str:
    if season["new"]:
        return "Added less than 90 days ago"
    if season["role"] == "airing":
        return "Still airing"
    if season["role"] == "latest":
        return "Latest season"
    if season["last_watched_ts"] is None:
        return "Never watched"
    return "Past season"


def _public_season(season: Dict) -> Dict:
    keys = ("id", "number", "bytes", "episodes", "role", "default", "selectable",
            "new", "note", "last_watched_ts", "added_ts", "torrent")
    row = {key: season[key] for key in keys}
    row["codec"] = season.get("codec") or ""
    row["quality"] = season.get("quality") or ""
    row["tag"] = season.get("tag") or _season_tag(season)
    row["label"] = season_label(season.get("number"))
    row["air_label"] = season.get("air_label") or ""
    row["index"] = season.get("index")
    row["months_idle"] = season.get("months_idle") or 0
    row["_runtime_min"] = season.get("_runtime_min") or 0
    row["_resolution"] = season.get("_resolution") or ""
    if int(season.get("_h264_episodes") or 0) > 0:
        row["_h264_bytes"] = int(season.get("_h264_bytes") or 0)
        row["_h264_runtime_min"] = int(season.get("_h264_runtime_min") or 0)
        row["_h264_episodes"] = int(season.get("_h264_episodes") or 0)
        row["_total_episodes"] = int(season.get("_total_episodes") or 0)
    return row


def status_tip(entry: Dict) -> str:
    """One sentence for both the row status and its tooltip."""
    if entry.get("status") == "ranked" and entry.get("index") is not None:
        if entry.get("kind") == "show":
            text = "Past seasons, each scored like a movie of that size"
        else:
            text = "%s × %.1f months since it was %s" % (
                format_size(entry.get("reclaim_bytes")),
                float(entry.get("months_idle") or 0),
                "watched" if entry.get("basis") == "watched" else "added",
            )
        if entry.get("favourite"):
            text += ", halved for a favourite"
        if entry.get("key_user"):
            text += ", halved because a key user watched it"
        return "%s = Deletability %s" % (text, "{:,}".format(int(entry.get("index") or 0)))
    if entry.get("status") == "new":
        note = next((item for item in entry.get("notes") or [] if "90 days" in item), "")
        return "Not ranked yet: %s" % (note.rstrip(".") or "added or watched in the last 90 days")
    if entry.get("bytes") == 0 and entry.get("kind") == "show":
        return "Not ranked: size is unknown"
    return "Not ranked: only the airing and latest seasons are left"


def user_names(rows) -> List[str]:
    names = []
    for row in rows or []:
        name = (row or {}).get("friendly_name") or (row or {}).get("username") or ""
        if name and name not in names:
            names.append(name)
    return names


def known_users() -> List[str]:
    payloads = _RUNTIME.get("payloads")
    if payloads is None and _RUNTIME.get("live"):
        view = _RUNTIME.get("view") or {}
        return list(view.get("known_users") or [])
    return user_names(_rows("get_users_table.json"))


def rank_entries(entries: List[Dict]) -> List[Dict]:
    ranked = [entry for entry in entries if entry.get("status") == "ranked"]
    ranked.sort(key=lambda entry: (-(entry.get("index") or 0), entry.get("id") or ""))
    for number, entry in enumerate(ranked, 1):
        entry["rank"] = number
    others = [entry for entry in entries if entry.get("status") != "ranked"]
    others.sort(key=lambda entry: (-int(entry.get("bytes") or 0), entry.get("id") or ""))
    entries[:] = ranked + others
    return entries


def apply_key_users(entries: List[Dict], names: Optional[List[str]]) -> List[Dict]:
    """Key-user watches lower Deletability. A watch in the last 90 days stays protected."""
    wanted = set(names or [])
    cutoff = clock() - GRACE_DAYS * DAY
    updated_entries: List[Dict] = []
    for orig in entries:
        entry = dict(orig)
        if "_base_status" not in entry:
            entry["_base_status"] = entry.get("status")
            entry["_base_reclaim"] = entry.get("reclaim_bytes")
            entry["_base_index"] = entry.get("index")
            entry["_base_notes"] = list(entry.get("notes") or [])
        entry["status"] = entry["_base_status"]
        entry["reclaim_bytes"] = entry["_base_reclaim"]
        entry["index"] = entry["_base_index"]
        notes = list(entry["_base_notes"])
        hits = [watcher for watcher in entry.get("watchers") or []
                if (watcher.get("name") or "") in wanted]
        entry["key_user"] = bool(hits)
        recent = any(int(watcher.get("last_watched_ts") or 0) >= cutoff for watcher in hits)
        if entry.get("kind") == "show" and isinstance(entry.get("seasons"), list):
            new_seasons = []
            for raw_season in entry["seasons"]:
                season = dict(raw_season)
                if "_base_index" not in season:
                    season["_base_index"] = season.get("index")
                    season["_base_default"] = season.get("default")
                    season["_base_new"] = season.get("new")
                season["index"] = season["_base_index"]
                season["default"] = season["_base_default"]
                season["new"] = season["_base_new"]
                s_watchers = season.get("_watchers") or season.get("watchers") or []
                s_hits = [w for w in s_watchers if (w.get("name") or "") in wanted] if s_watchers else hits
                season["key_user"] = bool(s_hits)
                s_recent = any(int(w.get("last_watched_ts") or 0) >= cutoff for w in s_hits)
                if s_recent and season.get("index") is not None:
                    season["index"] = None
                    season["default"] = False
                    season["new"] = True
                elif s_hits and season.get("index") is not None:
                    season["index"] = int(round(int(season["index"]) * 0.5))
                new_seasons.append(season)
            entry["seasons"] = new_seasons
        if recent and entry.get("status") == "ranked":
            entry["status"] = "new"
            entry["reclaim_bytes"] = 0
            entry["index"] = None
            entry["rank"] = None
            notes.insert(0, "Watched by a key user in the last 90 days.")
        elif hits and entry.get("status") == "ranked":
            if entry.get("kind") == "show" and entry.get("index") is not None:
                entry["index"] = int(round(int(entry["index"]) * 0.5))
            else:
                entry["index"] = reclaim_index(
                    int(entry.get("reclaim_bytes") or 0),
                    float(entry.get("months_idle") or 0),
                    bool(entry.get("favourite")),
                    True,
                )
            notes.insert(0, "Watched by a key user, so its Deletability is halved.")
        entry["notes"] = notes
        updated_entries.append(entry)
    entries[:] = updated_entries
    return rank_entries(entries)


def season_list(entries: List[Dict]) -> List[Dict]:
    """Past seasons across shows, ranked later by the page script."""
    rows = []
    for entry in entries or []:
        if entry.get("kind") != "show" or entry.get("kept"):
            continue
        for season in entry.get("seasons") or []:
            if season.get("role") != "past" or not season.get("bytes"):
                continue
            is_kept = bool(season.get("kept"))
            ranked = season.get("index") is not None
            basis_ts = season.get("last_watched_ts") or season.get("added_ts")
            rows.append({
                "id": season["id"],
                "kind": "season",
                "show_id": entry["id"],
                "title": "%s · %s" % (entry.get("title"), season_label(season.get("number"))),
                "year": entry.get("year"),
                "status": "ranked" if ranked else "new",
                "kept": is_kept,
                "key_user": bool(season.get("key_user")),
                "never": season.get("last_watched_ts") is None,
                "bytes": season.get("bytes"),
                "reclaim_bytes": season.get("bytes") if ranked else 0,
                "index": season.get("index"),
                "months_idle": season.get("months_idle") or 0,
                "basis": "watched" if season.get("last_watched_ts") else "added",
                "basis_ts": basis_ts,
                "favourite": bool(entry.get("favourite")),
                "last_watched_ts": season.get("last_watched_ts"),
                "added_ts": season.get("added_ts"),
                "added_note": "Oldest episode file",
                "torrent": season.get("torrent"),
                "poster_url": entry.get("poster_url"),
                "air_label": season.get("air_label") or "",
                "tag": season.get("tag") or "",
                "show_status": entry.get("show_status") or "",
                "seasons": [],
                "links": entry.get("links") or [],
                "status_tip": status_tip({
                    "status": "ranked" if ranked else "new",
                    "index": season.get("index"),
                    "kind": "season",
                    "reclaim_bytes": season.get("bytes"),
                    "months_idle": season.get("months_idle") or 0,
                    "basis": "watched" if season.get("last_watched_ts") else "added",
                    "favourite": bool(entry.get("favourite")),
                    "key_user": bool(season.get("key_user")),
                    "notes": [season.get("note")] if season.get("note") else [],
                }) if ranked or season.get("note") else (season.get("note") or ""),
                "notes": [season.get("air_label")] if season.get("air_label") else [],
                "quality": season.get("quality") or "",
                "codec": season.get("codec") or "",
                "manager": entry.get("manager") or "",
                "path": entry.get("path") or "",
                "monitored": entry.get("monitored"),
            })
    rows.sort(key=lambda row: (-(row.get("index") or 0), row.get("title") or ""))
    return rows


def slim_reclaim_entry(entry: Dict) -> Dict:
    """Fields the Reclaim list needs to filter, sort and draw a row."""
    seasons = []
    for season in entry.get("seasons") or []:
        seasons.append({
            "id": season.get("id"),
            "number": season.get("number"),
            "bytes": season.get("bytes"),
            "role": season.get("role"),
            "default": season.get("default"),
            "new": season.get("new"),
            "last_watched_ts": season.get("last_watched_ts"),
            "added_ts": season.get("added_ts"),
            "torrent": season.get("torrent"),
            "tag": season.get("tag"),
            "air_label": season.get("air_label"),
            "index": season.get("index"),
            "note": season.get("note"),
        })
    return {
        "id": entry.get("id"),
        "kind": entry.get("kind"),
        "title": entry.get("title"),
        "year": entry.get("year"),
        "status": entry.get("status"),
        "kept": entry.get("kept"),
        "never": entry.get("never"),
        "bytes": entry.get("bytes"),
        "reclaim_bytes": entry.get("reclaim_bytes"),
        "index": entry.get("index"),
        "last_watched_ts": entry.get("last_watched_ts"),
        "added_ts": entry.get("added_ts"),
        "added_note": entry.get("added_note"),
        "torrent": entry.get("torrent"),
        "status_tip": entry.get("status_tip"),
        "notes": entry.get("notes") or [],
        "poster_url": entry.get("poster_url"),
        "size_label": entry.get("size_label"),
        "reclaim_label": entry.get("reclaim_label"),
        "show_status": entry.get("show_status"),
        "partial": entry.get("partial"),
        "watchers": [{"name": watcher.get("name"), "progress": watcher.get("progress")}
                     for watcher in (entry.get("watchers") or [])[:2]],
        "seasons": seasons,
        "links": entry.get("links") or [],
        "quality": entry.get("quality") or "",
        "codec": entry.get("codec") or "",
        "manager": entry.get("manager") or "",
        "path": entry.get("path") or "",
        "monitored": entry.get("monitored"),
    }


def public_entry(entry: Dict) -> Dict:
    skip = {"links_src", "poster_key"}
    row = {k: v for k, v in entry.items() if not k.startswith("_") and k not in skip}
    if row.get("watchers"):
        row["watchers"] = [{k: v for k, v in watcher.items() if k != "history"}
                           for watcher in row["watchers"]]
        row["history_pending"] = True
    return row


def build_oversized(library: Optional[Dict] = None) -> List[Dict]:
    if library is None:
        library = build_library()
    skip_paths = _oversized_skip_paths()
    file_meta = _episode_file_meta()
    out = []
    seasons = {}
    for item in library["oversized_src"]:
        if item.get("kind") == "movie":
            row = _oversized_movie(item, skip_paths)
            if row:
                out.append(row)
            continue
        if item.get("kind") != "season":
            continue
        season_id = str(item.get("id") or "")
        parts = season_id.split("-")
        number = int(parts[2]) if len(parts) == 3 and parts[2].isdigit() else 0
        if number <= 0:
            continue
        seasons[season_id] = item
    for season_id, item in seasons.items():
        parts = season_id.split("-")
        series_id = parts[1]
        number = int(parts[2])
        files = [
            row for row in file_meta.get(str(series_id), [])
            if int(row.get("season") or 0) == number
        ]
        if files:
            row = _oversized_season_files(item, files, skip_paths)
        else:
            row = _oversized_season_fallback(item)
        if row:
            out.append(row)
    out.sort(key=lambda it: it["savings_bytes"], reverse=True)
    return out


def _hdr_label(media_info: Dict) -> str:
    text = str((media_info or {}).get("videoDynamicRangeType")
               or (media_info or {}).get("videoDynamicRange") or "")
    upper = text.upper()
    if "HDR" in upper or "DV" in upper or "DOVI" in upper:
        return text or "HDR"
    return ""


def _sample_path(path: str) -> bool:
    lower = str(path or "").lower()
    return "sample" in os.path.basename(lower) or "/sample" in lower or lower.endswith(".part")


def _oversized_skip_paths() -> set:
    skip = set()
    inventory = _tv_inventory() or {}
    for row in inventory.get("duplicates") or []:
        path = match.norm_path(row.get("path") or "")
        if path:
            skip.add(path)
    for row in _optional_rows("movie_copies.json"):
        for path in row.get("files") or []:
            skip.add(match.norm_path(path))
    return skip


def _episode_file_meta() -> Dict[str, List[Dict]]:
    cache = _optional_payload("sonarr_episodes.json", {}) or {}
    found = {}
    for series_id, item in cache.items():
        rows = (item or {}).get("file_meta")
        if rows:
            found[str(series_id)] = list(rows)
    return found


def _oversized_movie(item: Dict, skip_paths: set) -> Optional[Dict]:
    path = item.get("_file_path") or ""
    if item.get("_sample") or (path and match.norm_path(path) in skip_paths):
        return None
    if path and not localdb_file_present(path):
        return None
    runtime = oversized_runtime_min(
        item.get("_file_runtime"), item.get("_plex_duration"), item.get("_manager_runtime"))
    resolution = oversized_resolution(
        item.get("_quality_resolution"), item.get("_plex_width"), item.get("_plex_height"), path)
    expected = oversized_expected("movie", runtime, resolution)
    size = int(item.get("bytes") or 0)
    if size < INCOMPLETE_MIN_BYTES or not is_oversized("movie", size, expected):
        return None
    return _oversized_row(item, size, expected, runtime, resolution, item.get("codec") or "", item.get("_hdr") or "")


def _oversized_season_files(item: Dict, files: List[Dict], skip_paths: set) -> Optional[Dict]:
    flagged = []
    seen = set()
    for raw in files:
        path = match.norm_path(raw.get("path") or "")
        if not path or path in seen or path in skip_paths or _sample_path(path):
            continue
        seen.add(path)
        if not localdb_file_present(path):
            continue
        size = int(raw.get("bytes") or 0)
        if size < INCOMPLETE_MIN_BYTES:
            continue
        runtime = oversized_runtime_min(
            raw.get("runtime"), raw.get("plex_duration"), raw.get("episode_runtime"))
        resolution = oversized_resolution(
            raw.get("resolution"), raw.get("width"), raw.get("height"), path)
        expected = oversized_expected("tv", runtime, resolution)
        if not is_oversized("tv", size, expected):
            continue
        flagged.append({
            "bytes": size, "expected": expected, "runtime": runtime,
            "resolution": resolution, "codec": raw.get("codec") or "",
            "hdr": raw.get("hdr") or "", "path": path,
            "episode": int(raw.get("episode") or 0),
        })
    if not flagged:
        return None
    size = sum(row["bytes"] for row in flagged)
    expected = sum(row["expected"] for row in flagged)
    saving = size - expected
    if saving < OVERSIZED_TV_SEASON_MIN_SAVING:
        return None
    runtime = sum(row["runtime"] for row in flagged)
    row = _oversized_row(
        item, size, expected, runtime,
        _dominant(item["resolution"] for item in flagged),
        _dominant(item["codec"] for item in flagged),
        _dominant(item["hdr"] for item in flagged if item["hdr"]),
        episodes=len(flagged),
    )
    row["flagged_paths"] = [item["path"] for item in flagged]
    row["partial_season"] = len(flagged) < len(seen)
    return row


def _oversized_season_fallback(item: Dict) -> Optional[Dict]:
    """Season totals, used only until per-episode file metadata is cached."""
    runtime = int(item.get("_fallback_runtime") or 0)
    resolution = item.get("_fallback_resolution") or ""
    expected = oversized_expected("tv", runtime, resolution)
    size = int(item.get("bytes") or 0)
    if expected <= 0 or size < OVERSIZED_RATIO * expected:
        return None
    saving = size - expected
    if saving < OVERSIZED_TV_SEASON_MIN_SAVING:
        return None
    row = _oversized_row(item, size, expected, runtime, resolution, item.get("codec") or "", "")
    row["fallback"] = True
    return row


def _dominant(values) -> str:
    counts = {}
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        counts[text] = counts.get(text, 0) + 1
    if not counts:
        return ""
    if len(counts) > 1:
        return "Mixed"
    return next(iter(counts))


def _oversized_row(item, size, expected, runtime, resolution, codec, hdr, episodes=None) -> Dict:
    saving = size - expected
    row = {
        "id": item["id"], "kind": item["kind"], "title": item["title"],
        "subtitle": item.get("subtitle") or (str(item.get("year")) if item.get("year") else ""),
        "year": item.get("year"), "bytes": size,
        "quality": item.get("quality"), "never": item.get("never"),
        "typical_bytes": expected, "ratio": round(size / float(expected), 2) if expected else 0,
        "savings_bytes": saving, "resolution": resolution,
        "bitrate_mbps": bitrate_mbps(size, runtime), "runtime_min": runtime,
        "poster_key": item.get("poster_key"),
        "links_src": item.get("links_src") or {},
        "summary": _oversized_summary(item, saving),
        "codec": codec or item.get("codec") or "",
        "hdr": hdr or "",
        "episodes": item.get("episodes") if episodes is None else episodes,
        "last_watched_ts": item.get("last_watched_ts"),
        "watchers": item.get("watchers") or [],
        "history_pending": not (item.get("watchers") or []) and not item.get("never"),
        "torrent": bool(item.get("torrent")),
    }
    return row


def _oversized_summary(item: Dict, savings: int) -> str:
    return "About %s over a typical copy" % format_size(savings)


def build_summary(entries: Optional[List[Dict]] = None,
                  oversized: Optional[List[Dict]] = None,
                  empty: bool = False) -> Dict:
    if entries is None:
        entries = build_library()["entries"]
    if oversized is None:
        oversized = build_oversized()
    quota = _load("quota.json")
    split = categories.from_quota(quota, entries, used=int(quota.get("used") or 0) or None)
    movies = split["movies"]
    tv = split["tv"]
    music = split["music"]
    downloads = split["downloads"]
    other = split["other"]
    suggested = [e for e in entries if e["status"] == "ranked" and not e.get("kept")]
    never = [e for e in suggested if e["never"]]
    untracked = [e for e in entries if e.get("manager") == "Plex"]
    categories_rows = [
        {"key": "movies", "label": "Movies", "bytes": movies,
         "count": sum(1 for e in entries if e["kind"] == "movie"),
         "managed_bytes": int(quota.get("movies_managed_bytes") or 0),
         "untracked_bytes": int(quota.get("movies_untracked_bytes") or sum(e["bytes"] for e in untracked)),
         "untracked_count": len(untracked)},
        {"key": "tv", "label": "TV Shows", "bytes": tv,
         "count": sum(len(e.get("seasons") or []) for e in entries if e["kind"] == "show")},
        {"key": "music", "label": "Music", "bytes": music, "count": None},
        {"key": "other", "label": "Other", "bytes": other, "count": None},
    ]
    if downloads:
        categories_rows.append({"key": "downloads", "label": "Downloads", "bytes": downloads, "count": None})
    categories_rows.append({"key": "junk", "label": "Junk & caches",
                            "bytes": split["junk"], "count": None})
    summary = {
        "suggested_bytes": sum(e["reclaim_bytes"] for e in suggested),
        "suggested_count": len(suggested),
        "never_bytes": sum(e["reclaim_bytes"] for e in never),
        "never_count": len(never),
        "oversized_bytes": sum(it["savings_bytes"] for it in oversized),
        "oversized_count": len(oversized),
        "categories": categories_rows,
        "junk_bytes": int(quota["junk_bytes"]),
    }
    if empty:
        for key in ("suggested_bytes", "suggested_count", "never_bytes", "never_count",
                    "oversized_bytes", "oversized_count"):
            summary[key] = 0
    return summary


def codec_family(value: Any) -> str:
    text = str(value or "").strip().lower().replace(".", "").replace("-", "").replace(" ", "")
    if text in ("h264", "x264", "avc", "avc1", "v_mpeg4/iso/avc"):
        return "H.264"
    if text in ("h265", "x265", "hevc", "hvc1", "hev1"):
        return "HEVC"
    if "av1" in text:
        return "AV1"
    if "vp9" in text:
        return "VP9"
    if "mpeg2" in text:
        return "MPEG-2"
    if not text:
        return "Unknown"
    return str(value).strip().upper()


def _collection_name(movie: Dict) -> str:
    collection = movie.get("collection") or {}
    if isinstance(collection, dict):
        return str(collection.get("title") or collection.get("name") or "").strip()
    return str(collection or "").strip()


def _tmdb_id(entry: Dict) -> str:
    src = entry.get("links_src") or {}
    if src.get("tmdb") not in (None, "", 0, "0"):
        return str(src.get("tmdb"))
    for guid in entry.get("guids") or []:
        text = str(guid)
        if "tmdb://" in text:
            return text.split("tmdb://", 1)[1].split("?", 1)[0].split("/", 1)[0]
        if "themoviedb://" in text:
            return text.split("themoviedb://", 1)[1].split("?", 1)[0].split("/", 1)[0]
    return ""


def _attach_attrs(entries: List[Dict]) -> None:
    movies = {int(row["id"]): row for row in _load("radarr_movies.json")}
    extra = _optional_payload("library_attrs.json", {}) or {}
    movie_extra = extra.get("movies") or {}
    by_tmdb = {}
    for entry in entries:
        if entry["kind"] == "movie" and str(entry["id"]).startswith("movie-"):
            raw = movies.get(int(entry["id"].split("-", 1)[1])) or {}
            hint = movie_extra.get(str(raw.get("id") or "")) or {}
            entry["collection"] = _collection_name(raw) or str(hint.get("collection") or "")
            tmdb = _tmdb_id(entry) or str(raw.get("tmdbId") or "")
            if tmdb and entry["collection"]:
                by_tmdb[tmdb] = entry["collection"]
        else:
            entry["collection"] = entry.get("collection") or ""
        entry["codec_family"] = codec_family(entry.get("codec"))
        if entry["kind"] == "show":
            codecs = []
            for season in entry.get("seasons") or []:
                season_codec = codec_family(season.get("codec") or entry.get("codec"))
                season["codec_family"] = season_codec
                codecs.append(season_codec)
            if codecs and all(item == codecs[0] for item in codecs):
                entry["codec_family"] = codecs[0]
            elif codecs:
                entry["codec_family"] = "Mixed"
    for entry in entries:
        if entry["kind"] != "movie" or entry.get("collection"):
            continue
        tmdb = _tmdb_id(entry)
        if tmdb and tmdb in by_tmdb:
            entry["collection"] = by_tmdb[tmdb]


def _leaf(entry: Dict) -> Dict:
    return {"id": entry["id"], "name": entry["title"], "bytes": int(entry["bytes"])}


def _episode_children(show: Dict, season: Dict) -> List[Dict]:
    show_key = str(show.get("id") or "").split("-")[-1]
    stored = [row for row in _optional_rows("episodes.json")
              if str(row.get("show_id") or "") == show_key
              and int(row.get("season") or 0) == int(season["number"])]
    if not stored:
        payload = _optional_payload("episodes.json", [])
        if isinstance(payload, list):
            stored = [row for row in payload
                      if str(row.get("show_id") or "") == show_key
                      and int(row.get("season") or 0) == int(season["number"])]
    if stored:
        children = [{"id": row["id"], "name": row.get("title") or ("Episode %s" % row.get("episode")),
                     "bytes": int(row.get("bytes") or 0)} for row in stored if int(row.get("bytes") or 0)]
        season_bytes = int(season.get("bytes") or 0)
        episode_bytes = sum(child["bytes"] for child in children)
        # Plex can list files the season size on Reclaim does not include.
        # Keep the season at the Reclaim size and split that size instead.
        if season_bytes > 0 and episode_bytes > season_bytes:
            stored = []
        else:
            return children
    count = int(season.get("episodes") or 0)
    if count <= 0:
        return []
    each = int(season["bytes"]) // count
    rest = int(season["bytes"]) - each * count
    children = []
    for number in range(1, count + 1):
        size = each + (rest if number == count else 0)
        children.append({
            "id": "episode-%s-%s-%s" % (str(show["id"]).split("-", 1)[1], season["number"], number),
            "name": "Episode %d" % number,
            "bytes": size,
        })
    return children


def build_tree(entries: Optional[List[Dict]] = None) -> Dict:
    if entries is None:
        entries = build_library()["entries"]
    quota = build_quota()
    movies = [e for e in entries if e["kind"] == "movie"]
    shows = [e for e in entries if e["kind"] == "show"]
    summary = build_summary(entries, [])
    cats = {c["key"]: c["bytes"] for c in summary["categories"]}
    collections = {}
    loose = []
    for entry in movies:
        name = str(entry.get("collection") or "").strip()
        if name:
            collections.setdefault(name, []).append(entry)
        else:
            loose.append(entry)
    movie_children = []
    for name, rows in collections.items():
        if len(rows) == 1:
            movie_children.append(_leaf(rows[0]))
            continue
        movie_children.append({
            "key": "collection-" + name, "name": name,
            "bytes": sum(row["bytes"] for row in rows),
            "children": [_leaf(row) for row in sorted(rows, key=lambda row: -row["bytes"])],
        })
    for entry in loose:
        movie_children.append(_leaf(entry))
    movie_children.sort(key=lambda row: -row["bytes"])
    extras = int((_optional_payload("movie_extras.json", {}) or {}).get("bytes") or 0)
    if extras > 0:
        movie_children.append({
            "key": "extras-movies", "name": "Extras", "bytes": extras,
            "tip": "Samples, extras and subtitles in the Movies folders.",
        })
    look = _optional_payload("look.json", {}) or {}
    artists = ((look.get("music") or {}).get("artists") or [])
    music_bytes = cats.get("music") or 0
    music_node = {"key": "music", "name": "Music", "bytes": music_bytes}
    if artists and music_bytes:
        children = []
        for row in artists:
            node = {"key": "artist-" + row["name"], "name": row["name"], "bytes": int(row.get("bytes") or 0)}
            albums = row.get("albums") or []
            if albums:
                node["children"] = [
                    {"key": "album-%s-%s" % (row["name"], album.get("name")),
                     "name": album.get("name") or "Album",
                     "bytes": int(album.get("bytes") or 0)}
                    for album in albums if int(album.get("bytes") or 0)
                ]
            children.append(node)
        music_node["children"] = children
    tree = {
        "key": "used", "name": "Used", "bytes": quota["used"], "total": quota["total"],
        "free": quota["free"],
        "children": [
            {"key": "movies", "name": "Movies", "bytes": cats["movies"], "children": movie_children},
            {"key": "tv", "name": "TV Shows", "bytes": cats["tv"],
             "children": [{
                 "id": e["id"], "name": e["title"], "bytes": e["bytes"],
                 "children": [{
                     "id": s["id"], "name": season_label(s["number"]),
                     "bytes": s["bytes"],
                     "children": _episode_children(e, s),
                 } for s in e["seasons"]],
             } for e in sorted(shows, key=lambda e: -e["bytes"])]},
            music_node,
            {"key": "other", "name": "Other", "bytes": cats.get("other") or 0},
            {"key": "downloads", "name": "Downloads", "bytes": cats.get("downloads") or 0},
            {"key": "junk", "name": "Junk & caches", "bytes": cats.get("junk") or 0},
        ],
    }
    return balance_chart(tree)


def balance_chart(node: Dict) -> Dict:
    """Make each node's children sum to that node, without exceeding it."""
    out = dict(node)
    kids = [child for child in (out.get("children") or [])
            if not str(child.get("key") or "").startswith("unmatched-")]
    parent = int(out.get("bytes") or 0)
    balanced = []
    for child in kids:
        balanced.append(balance_chart(child))
    positive = [child for child in balanced if int(child.get("bytes") or 0) > 0]
    total = sum(int(child.get("bytes") or 0) for child in positive)
    # Keep the parent at its own size, including the header total. Children
    # that are short leave the remainder as Other / unmatched. Children are
    # not allowed to rewrite a Reclaim size or the header.
    if positive and parent > total:
        balanced.append({
            "key": "unmatched-" + str(out.get("key") or out.get("id") or "node"),
            "name": "Other / unmatched",
            "bytes": parent - total,
            "tip": "Folder bytes the library list does not name: samples, extras, subtitles, or files the last scan has not classified yet.",
        })
    if "children" in out or balanced:
        out["children"] = balanced
    return out


def chart_slice(node: Dict, depth: int = 2) -> Dict:
    """Compact node with at most `depth` levels of children."""
    out = {
        "key": node.get("key") or node.get("id"),
        "name": node.get("name") or "",
        "bytes": int(node.get("bytes") or 0),
    }
    if node.get("id"):
        out["id"] = node["id"]
    if node.get("tip"):
        out["tip"] = node["tip"]
    if node.get("total") is not None:
        out["total"] = int(node["total"])
    if node.get("free") is not None:
        out["free"] = int(node["free"])
    kids = node.get("children") or []
    if depth <= 0:
        if kids:
            out["more"] = True
        return out
    if kids:
        out["children"] = [chart_slice(child, depth - 1) for child in kids if int(child.get("bytes") or 0)]
    return out


def find_chart_node(node: Dict, node_id: str) -> Optional[Dict]:
    if str(node.get("key") or node.get("id") or "") == str(node_id):
        return node
    for child in node.get("children") or []:
        found = find_chart_node(child, node_id)
        if found is not None:
            return found
    return None


def chart_payload(node_id: str = "") -> Dict:
    view = _RUNTIME.get("view") or {}
    tree = view.get("chart")
    if tree is None:
        if _RUNTIME.get("live") and _RUNTIME.get("payloads") is None:
            tree = view.get("tree") or {
                "key": "used", "name": "Used", "bytes": 0, "total": 0, "free": 0, "children": [],
            }
        else:
            data = page_data()
            tree = data.get("chart") or build_tree(data.get("entries") or [])
    if not node_id or node_id == "used":
        return chart_slice(tree, 3)
    found = find_chart_node(tree, node_id)
    if found is None:
        return {}
    return chart_slice(found, 2)


def build_look(entries: Optional[List[Dict]] = None) -> Dict[str, Any]:
    if entries is None:
        entries = build_library()["entries"]
    stored = _optional_payload("look.json", {}) or {}
    incomplete = [row for row in (stored.get("incomplete") or [])
                  if int(row.get("bytes") or 0) >= INCOMPLETE_MIN_BYTES]
    music = stored.get("music") or {}
    h264 = []
    uhd = []
    for entry in entries:
        if entry["kind"] == "movie":
            family = entry.get("codec_family") or codec_family(entry.get("codec"))
            if family == "H.264":
                saving = _h264_saving(entry)
                if saving:
                    h264.append(_look_item(entry, saving))
            mq = str(entry.get("quality") or "").lower()
            if str(entry.get("_resolution") or "").startswith("2160") or "2160" in mq or "4k" in mq:
                uhd.append(_look_item(entry, 0))
        elif entry["kind"] == "show":
            for season in entry.get("seasons") or []:
                family = season.get("codec_family") or codec_family(season.get("codec"))
                quality = season.get("quality") or ""
                row = {
                    "id": season["id"], "kind": "season", "title": entry["title"],
                    "subtitle": season_label(season["number"]),
                    "bytes": season["bytes"], "quality": quality,
                    "codec": family, "links": [],
                    "links_src": entry.get("links_src") or {},
                    "path": entry.get("path") or "",
                    "year": entry.get("year") or "",
                    "added_ts": season.get("added_ts") or "",
                    "manager": entry.get("manager") or "",
                    "poster_key": entry.get("poster_key") or "",
                    "show_id": entry["id"],
                    "show_status": entry.get("show_status") or "",
                }
                h264_bytes = int(season.get("_h264_bytes") or 0)
                h264_eps = int(season.get("_h264_episodes") or 0)
                total_eps = int(season.get("_total_episodes") or 0)
                if family == "H.264" or (h264_bytes >= _h264_limits()[0]):
                    h264_rt = int(season.get("_h264_runtime_min") or 0) or season.get("_runtime_min") or entry.get("_runtime_min") or 0
                    saving = _h264_saving({
                        "bytes": h264_bytes or season["bytes"],
                        "_runtime_min": h264_rt,
                        "_resolution": season.get("_resolution") or "",
                        "quality": quality,
                    })
                    if saving:
                        h264_row = dict(row)
                        if 0 < h264_eps < total_eps:
                            h264_row["subtitle"] = "%s · %d of %d H.264" % (season_label(season["number"]), h264_eps, total_eps)
                        h264_row["codec"] = "H.264"
                        h264_row["saving_bytes"] = saving
                        h264.append(h264_row)
                sq = quality.lower()
                if "4k" in sq or "2160" in sq or str(season.get("_resolution") or "").startswith("2160"):
                    uhd.append(row)
    never = [entry for entry in entries if entry.get("never") and entry.get("status") == "ranked"
             and not entry.get("kept")]
    h264.sort(key=lambda row: -row["bytes"])
    uhd.sort(key=lambda row: -row["bytes"])
    return {
        "incomplete": {
            "count": len(incomplete),
            "bytes": sum(int(row.get("bytes") or 0) for row in incomplete),
            "items": incomplete,
        },
        "h264": {
            "count": len(h264),
            "bytes": sum(int(row["bytes"]) for row in h264),
            "saving_bytes": sum(int(row.get("saving_bytes") or 0) for row in h264),
            "items": h264,
        },
        "music": {
            "count": int(music.get("files") or 0),
            "bytes": int(music.get("bytes") or 0),
            "items": list(music.get("artists") or []),
        },
        "uhd": {
            "count": len(uhd),
            "bytes": sum(int(row["bytes"]) for row in uhd),
            "items": uhd,
        },
        "never": {
            "count": len(never),
            "bytes": sum(int(entry.get("reclaim_bytes") or 0) for entry in never),
        },
        "duplicates": _duplicate_look(),
    }


def _duplicate_look() -> Dict[str, Any]:
    rows = list(_optional_payload("movie_copies.json", []) or [])
    if not rows:
        rows = list((_optional_payload("tv_files.json", {}) or {}).get("duplicates") or [])
    else:
        seen = {row.get("id") for row in rows}
        for row in (_optional_payload("tv_files.json", {}) or {}).get("duplicates") or []:
            if row.get("id") not in seen:
                rows.append(row)
    return {
        "count": len(rows),
        "bytes": sum(int(row.get("bytes") or 0) for row in rows),
        "items": rows,
    }


def _h264_limits() -> Tuple[int, int, float]:
    settings = _RUNTIME.get("settings") or {}
    return (
        int(settings.get("h264_min_bytes") or H264_MIN_BYTES),
        int(settings.get("h264_min_saving") or H264_MIN_SAVING),
        float(settings.get("h264_min_ratio") or H264_MIN_RATIO),
    )


def _h264_saving(entry: Dict) -> int:
    """Estimate bytes saved by a same-resolution HEVC copy. Zero means hide it."""
    size = int(entry.get("bytes") or 0)
    runtime = int(entry.get("_runtime_min") or entry.get("runtime_min") or 0)
    resolution = entry.get("_resolution") or entry.get("resolution") or ""
    if not resolution:
        quality = str(entry.get("quality") or "")
        resolution = resolution_label(quality) if quality else ""
    minimum, min_saving, min_ratio = _h264_limits()
    if size < minimum or runtime <= 0 or not resolution:
        return 0
    # HEVC is typically about 55% of an H.264 bitrate at the same resolution.
    target_mbps = TYPICAL_BITRATE_MBPS.get(resolution, TYPICAL_BITRATE_MBPS["1080p"]) * 0.55
    target = int(runtime * 60 * target_mbps * 1000000 / 8)
    current_mbps = bitrate_mbps(size, runtime)
    if current_mbps <= target_mbps:
        return 0
    saving = size - target
    if saving < min_saving or saving < size * min_ratio:
        return 0
    return saving


def _look_item(entry: Dict, saving: int) -> Dict:
    return {
        "id": entry["id"], "kind": entry["kind"], "title": entry["title"],
        "subtitle": str(entry.get("year") or "") if entry.get("year") else "", "bytes": entry["bytes"],
        "quality": entry.get("quality") or "", "codec": entry.get("codec_family") or "",
        "saving_bytes": saving, "links_src": entry.get("links_src") or {},
        "poster_key": entry.get("poster_key") or "",
        "show_status": entry.get("show_status") or "",
        "path": entry.get("path") or "", "year": entry.get("year") or "",
        "added_ts": entry.get("added_ts") or "", "manager": entry.get("manager") or "",
    }


def plan(target_bytes: int, exclude_ids: Optional[List[str]] = None,
         entries: Optional[List[Dict]] = None,
         keep_ids: Optional[List[str]] = None) -> Dict:
    exclude = set(exclude_ids or [])
    if entries is None:
        entries = build_library()["entries"]
    if keep_ids is None:
        kept = {e["id"] for e in entries if e.get("kept")}
    else:
        kept = set(keep_ids)
    ranked = [e for e in entries if e["status"] == "ranked"]
    ranked.sort(key=lambda e: (e["rank"] is None, e["rank"] or 0, e["id"]))
    available = sum(e["reclaim_bytes"] for e in ranked
                    if e["id"] not in exclude and e["id"] not in kept and e["reclaim_bytes"] > 0)
    picked = []
    total = 0
    for entry in ranked:
        if total >= target_bytes:
            break
        if entry["id"] in exclude or entry["id"] in kept or entry["reclaim_bytes"] <= 0:
            continue
        picked.append(entry)
        total += entry["reclaim_bytes"]
    return {
        "target_bytes": target_bytes,
        "picked": [e["id"] for e in picked],
        "bytes": total,
        "met": total >= target_bytes,
        "available_bytes": available,
    }


def _id_list(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def parse_plan_args(target_gb: Optional[str], exclude: Optional[str],
                    keep: Optional[str] = None, keep_present: bool = False
                    ) -> Tuple[Optional[int], Optional[List[str]], Optional[List[str]], Optional[str]]:
    if target_gb is None or str(target_gb).strip() == "":
        return None, None, None, "target_gb is required"
    try:
        value = float(str(target_gb).strip())
    except ValueError:
        return None, None, None, "target_gb must be a positive number"
    if not math.isfinite(value) or value <= 0 or value > PLAN_CAP_GB:
        return None, None, None, "target_gb must be between 0 and %d" % PLAN_CAP_GB
    keep_ids = _id_list(keep) if keep_present else None
    return int(value * GiB), _id_list(exclude), keep_ids, None


def _cached_plex_server_id(cfg: Any) -> str:
    data_dir = getattr(cfg, "data_dir", "") or ""
    path = os.path.join(data_dir, "plex_server_id") if data_dir else ""
    if path and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return ""
    return ""


def link_settings(cfg: Any = None) -> Dict[str, str]:
    links = dict(DEFAULT_LINKS)
    if cfg is None:
        return links
    # Service base URLs win, so the Open in menu follows the same addresses
    # Headroom uses to read the library.
    mapping = {
        "radarr_url": getattr(cfg, "radarr_url", "") or "",
        "sonarr_url": getattr(cfg, "sonarr_url", "") or "",
        "tautulli_url": getattr(cfg, "tautulli_url", "") or "",
        "plex_url": "https://app.plex.tv/desktop",
        "transmission_url": getattr(cfg, "transmission_url", "") or "",
    }
    for key, value in mapping.items():
        if value:
            links[key] = value.rstrip("/")
    links["plex_server_id"] = (
        getattr(cfg, "plex_server_id", "") or _cached_plex_server_id(cfg)
    )
    return links


def entry_links(entry: Dict, links: Dict[str, str]) -> List[Dict]:
    src = entry.get("links_src") or {}
    out = []
    if entry.get("kind") == "movie" and src.get("tmdb"):
        out.append({"app": "radarr", "label": "Radarr",
                    "url": "%s/movie/%s" % (links["radarr_url"], src["tmdb"])})
    if entry.get("kind") in ("show", "season") and src.get("slug"):
        out.append({"app": "sonarr", "label": "Sonarr",
                    "url": "%s/series/%s" % (links["sonarr_url"], src["slug"])})
    if src.get("rating_key") and links.get("plex_server_id"):
        out.append({
            "app": "plex", "label": "Plex",
            "url": "https://app.plex.tv/desktop/#!/server/%s/details?key=%%2Flibrary%%2Fmetadata%%2F%s" % (
                links["plex_server_id"], src["rating_key"]),
        })
        out.append({"app": "tautulli", "label": "Tautulli",
                    "url": "%s/info?rating_key=%s" % (links["tautulli_url"], src["rating_key"])})
    if src.get("torrent"):
        base = links["transmission_url"].rstrip("/")
        if not base.endswith("/transmission/web"):
            base = base + "/transmission/web/"
        out.append({"app": "transmission", "label": "Transmission", "url": base})
    return out


def decorate(entries: List[Dict], oversized: List[Dict], links: Dict[str, str],
             poster_for) -> Tuple[List[Dict], List[Dict]]:
    public = []
    for entry in entries:
        row = public_entry(entry)
        key = entry.get("poster_key")
        row["poster_url"] = poster_for(key) if key else None
        row["links"] = entry_links(entry, links)
        row["status_tip"] = status_tip(entry)
        public.append(row)
    over = []
    for item in oversized:
        row = {k: v for k, v in item.items() if k not in ("poster_key", "links_src")}
        if row.get("watchers"):
            row["watchers"] = [{k: v for k, v in watcher.items() if k != "history"}
                               for watcher in row["watchers"]]
            row["history_pending"] = True
        key = item.get("poster_key")
        row["poster_url"] = poster_for(key) if key else None
        kind = "show" if str(item["id"]).startswith("season-") else item["kind"]
        fake = {"kind": kind, "links_src": item.get("links_src") or {}}
        row["links"] = entry_links(fake, links)
        over.append(row)
    return public, over


def build_quota() -> Dict:
    quota = _load("quota.json")
    used, total = int(quota["used"]), int(quota["total"])
    history = quota.get("history") or {}
    percent = used / total * 100 if total else None
    points = history.get("7d") or []
    used_now = used
    return {
        "used": used, "total": total, "free": max(total - used, 0),
        "percent": round(percent, 1) if percent is not None else 0.0,
        "change_24h": _change_from(points, used_now, clock() - 86400),
        "change_7d": _change_from(points, used_now, clock() - 7 * 86400),
        "ts": clock(), "_percent_raw": percent,
    }


def _point_used(row: List) -> int:
    if len(row) >= 8:
        return sum(int(value) for value in row[1:-1])
    if len(row) >= 5:
        return sum(int(value) for value in row[1:-1])
    return int(row[1])


def _change_from(points: List, used: int, since: int) -> Optional[int]:
    past = next((row for row in points if row[0] >= since), None)
    if past is None and points:
        past = points[0]
    return None if not past else used - _point_used(past)


def build_report(empty: bool = False) -> Dict:
    report = json.loads(json.dumps(_load("reclaim_report.json")))
    if empty:
        report["leftovers"]["items"] = []
        report["junk"] = []
        report["files"] = []
        report["duplicates"] = []
    return report


def build_scan() -> Dict:
    tree = _load("directories.json")
    return {"ts": int(tree["ts"]), "total": int(tree["total"])}


def dir_listing(path: str, limit: int = 15) -> Optional[Dict]:
    node = _find_node(_load("directories.json")["root"], path)
    if node is None:
        return None
    children = node.get("children") or {}
    ranked = sorted(children.items(), key=lambda kv: kv[1].get("bytes") or 0, reverse=True)
    shown, rest_rows = ranked[:limit], ranked[limit:]
    child_bytes = sum(int(ch.get("bytes") or 0) for _, ch in ranked)
    listing_path = path.strip("/")
    directories = []
    for name, child in shown:
        child_path = name if not listing_path else listing_path + "/" + name
        directories.append({
            "name": name, "path": child_path,
            "bytes": int(child.get("bytes") or 0),
            "freeable": child.get("freeable"),
            "expandable": bool(child.get("children")),
        })
    return {
        "path": listing_path, "bytes": int(node.get("bytes") or 0),
        "freeable": node.get("freeable"), "directories": directories,
        "loose": max(int(node.get("bytes") or 0) - child_bytes, 0),
        "rest": {"count": len(rest_rows),
                 "bytes": sum(int(ch.get("bytes") or 0) for _, ch in rest_rows)},
    }


def _find_node(root: Dict, path: str) -> Optional[Dict]:
    node = root
    path = (path or "").strip("/")
    if not path:
        return node
    for part in path.split("/"):
        children = node.get("children") or {}
        if part not in children:
            return None
        node = children[part]
    return node


def directories_payload(path: str = "") -> Dict:
    tree = _load("directories.json")
    path = (path or "").strip("/")
    listing = dir_listing(path)
    if listing is None and path:
        listing = dir_listing("")
    return {
        "scan": {
            "ts": int(tree["ts"]), "root": tree.get("root_path") or "/home/preview",
            "total": int(tree["total"]), "duration": tree.get("duration") or 1.0,
            "listing": listing,
        },
        "enabled": True, "scanning": False, "error": None, "interval": 21600,
    }


def history_payload(rng: str) -> Dict:
    if rng not in ("24h", "7d", "30d", "90d", "1y"):
        rng = "90d"
    history = _load("quota.json").get("history") or {}
    if rng == "24h" and "24h" not in history:
        week = list(history.get("7d") or [])
        if week:
            cutoff = week[-1][0] - 86400
            points = [p for p in week if p[0] >= cutoff]
        else:
            points = []
    else:
        points = list(history.get(rng) or [])
    return {"range": rng, "grain": "hourly" if rng in ("24h", "7d", "30d") else "daily",
            "points": points, "estimated": [False] * len(points), "estimate_note": None}


def page_data(state: str = "ready") -> Dict:
    cached = _RUNTIME.get("view")
    if cached is not None and state == "ready":
        return cached
    # Live page requests serve the saved view and do not have source payloads.
    if cached is not None and _RUNTIME.get("live") and _RUNTIME.get("payloads") is None:
        return cached
    library = build_library()
    oversized = build_oversized(library)
    empty = state == "empty"
    quota = build_quota()
    percent = quota.pop("_percent_raw")
    entries = [] if empty else library["entries"]
    over = [] if empty else oversized
    chart = build_tree(library["entries"]) if not empty else {
        "key": "used", "name": "Used", "bytes": quota["used"], "total": quota["total"],
        "free": quota["free"], "children": [],
    }
    return {
        "now": clock(), "quota_raw": quota, "percent_raw": percent,
        "entries": entries,
        "oversized": over,
        "summary": build_summary(library["entries"], oversized, empty=empty),
        "chart": chart,
        "tree": chart_slice(chart, 3),
        "look": build_look(library["entries"]) if not empty else {
            "incomplete": {"count": 0, "bytes": 0, "items": []},
            "h264": {"count": 0, "bytes": 0, "saving_bytes": 0, "items": []},
            "music": {"count": 0, "bytes": 0, "items": []},
            "uhd": {"count": 0, "bytes": 0, "items": []},
            "never": {"count": 0, "bytes": 0},
            "duplicates": {"count": 0, "bytes": 0, "items": []},
        },
        "report": build_report(empty=empty),
        "scan": build_scan(),
    }


def art_spec(entry_id: str) -> Optional[Dict]:
    view = _RUNTIME.get("view")
    if view and view.get("entries") is not None:
        entries = view.get("entries") or []
    elif _RUNTIME.get("live") and not _RUNTIME.get("payloads"):
        return None
    else:
        try:
            entries = build_library()["entries"]
        except (KeyError, TypeError, ValueError):
            return None
    for entry in entries:
        if entry["id"] == entry_id or any(s["id"] == entry_id for s in entry.get("seasons") or []):
            hue = user_hue(entry["title"]) % 360
            variant = sum(ord(ch) for ch in entry_id) % 4
            return {"title": entry["title"], "year": entry["year"],
                    "hue": hue, "variant": variant, "kind": entry["kind"]}
    if not _RUNTIME.get("live"):
        from .. import fixes
        for group in fixes.fixture_fixes().get("groups") or []:
            for item in group.get("items") or []:
                if item.get("poster_id") == entry_id or item.get("id") == entry_id:
                    hue = user_hue(item["title"]) % 360
                    variant = sum(ord(ch) for ch in entry_id) % 4
                    return {"title": item["title"], "year": item.get("year") or "",
                            "hue": hue, "variant": variant, "kind": "movie"}
    return None


def format_size(value: Optional[int]) -> str:
    """1024-based sizes. GB keeps one decimal below 100 GB; TB keeps two."""
    if value is None:
        return "–"
    n = abs(int(value))
    sign = "-" if int(value) < 0 else ""
    if n == 0:
        return "0\u00a0B"
    if n < 1024:
        return "%s< 0.1\u00a0MB" % sign
    if n < 1024 ** 2:
        return "%s%d\u00a0KB" % (sign, max(1, int(round(n / 1024.0))))
    units = ["MB", "GB", "TB", "PB"]
    idx, amount = 0, n / float(1024 ** 2)
    while idx < len(units) - 1 and amount >= 1024:
        amount /= 1024.0
        idx += 1
    unit = units[idx]
    if unit == "MB":
        text = "%.0f" % amount
        if float(text) >= 1000 and idx < len(units) - 1:
            amount /= 1024.0
            idx += 1
            unit = units[idx]
            text = "%.1f" % amount
    elif unit == "GB":
        if amount < 100:
            text = "%.1f" % amount
            if float(text) >= 100:
                text = "%.0f" % amount
        else:
            text = "%.0f" % amount
        if float(text) >= 1024 and idx < len(units) - 1:
            amount /= 1024.0
            idx += 1
            unit = units[idx]
            text = "%.2f" % amount
    else:
        text = "%.2f" % amount
        if float(text) >= 1000 and idx < len(units) - 1:
            amount /= 1024.0
            unit = units[idx + 1]
            text = "%.2f" % amount
    return "%s%s\u00a0%s" % (sign, text, unit)


def format_size_compact(value: Optional[int]) -> str:
    """Whole units for short labels: 33.6 GB becomes 34 GB."""
    if value is None:
        return "–"
    n = abs(int(value))
    sign = "-" if int(value) < 0 else ""
    if n < 1024 ** 3:
        return format_size(value).replace("\u00a0", " ")
    amount = n / float(1024 ** 3)
    unit = "GB"
    if amount >= 1024:
        amount /= 1024.0
        unit = "TB"
        text = "%.1f" % amount
        if text.endswith(".0"):
            text = text[:-2]
    else:
        text = "%d" % int(round(amount))
    return "%s%s %s" % (sign, text, unit)


def format_count(value: Optional[int]) -> str:
    if value is None:
        return "–"
    return "{:,}".format(int(value))


def plural(count: int, one: str, many: Optional[str] = None) -> str:
    n = int(count)
    word = one if n == 1 else (many or one + "s")
    return "%s %s" % (format_count(n), word)


def display_name(name: Optional[str]) -> str:
    text = str(name or "")
    if "@" in text:
        return text.split("@", 1)[0]
    return text


def format_ago(ts: Optional[int], now: Optional[int] = None) -> str:
    if ts is None:
        return "never"
    if now is None:
        now = clock()
    days = max(0, now - int(ts)) // 86400
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return "%d days ago" % days
    if days < 60:
        weeks = max(1, days // 7)
        return "1 week ago" if weeks == 1 else "%d weeks ago" % weeks
    months = _months_between(int(ts), now) or 1
    if months < 24:
        return "1 month ago" if months == 1 else "%d months ago" % months
    years = months // 12
    return "1 year ago" if years == 1 else "%d years ago" % years


def _months_between(ts: int, now: int) -> int:
    start = datetime.fromtimestamp(ts, tz=timezone.utc)
    end = datetime.fromtimestamp(now, tz=timezone.utc)
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def format_day(ts: Optional[int]) -> str:
    if ts is None:
        return "–"
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    return "%d %s" % (dt.day, dt.strftime("%b %Y"))
