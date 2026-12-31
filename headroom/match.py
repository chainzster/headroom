"""Match Plex items to Sonarr and Radarr by title and year, then path or id."""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

_GUID_MARKERS = (
    ("themoviedb://", "tmdb"),
    ("thetvdb://", "tvdb"),
    ("imdb://", "imdb"),
    ("tmdb://", "tmdb"),
    ("tvdb://", "tvdb"),
)
_ARTICLES = re.compile(r"^(the|a|an)\s+")
_PUNCT = re.compile(r"[^a-z0-9]+")


def norm_path(path: str) -> str:
    if not path:
        return ""
    norm = os.path.normpath(path)
    if norm == os.sep:
        return os.sep
    return norm.rstrip("/")


def guid_tokens(value: str) -> List[str]:
    """External ids from a Plex guid, including themoviedb and thetvdb agents."""
    text = str(value or "")
    lowered = text.lower()
    found = []
    for marker, kind in _GUID_MARKERS:
        start = 0
        while True:
            at = lowered.find(marker, start)
            if at < 0:
                break
            rest = text[at + len(marker):]
            ident = []
            for ch in rest:
                if ch.isalnum():
                    ident.append(ch)
                else:
                    break
            if ident:
                ident_text = "".join(ident)
                if kind == "imdb":
                    if not ident_text.lower().startswith("tt"):
                        ident_text = "tt" + ident_text
                    ident_text = ident_text.lower()
                found.append("%s://%s" % (kind, ident_text))
            start = at + len(marker)
    return found


def parse_guid(value: str) -> Optional[Tuple[str, str]]:
    tokens = guid_tokens(value)
    if not tokens:
        return None
    kind, ident = tokens[0].split("://", 1)
    return kind, ident


def guids_from_metadata(meta: Dict) -> Dict[str, str]:
    found = {}  # type: Dict[str, str]
    values = []  # type: List[str]
    if meta.get("guid"):
        values.append(str(meta["guid"]))
    for item in meta.get("guids") or []:
        if isinstance(item, dict):
            values.append(str(item.get("id") or item.get("guid") or ""))
        else:
            values.append(str(item))
    for value in values:
        for token in guid_tokens(value):
            kind, ident = token.split("://", 1)
            found[kind] = ident
    return found


def metadata_paths(meta: Dict) -> List[str]:
    paths = []
    for media in meta.get("media_info") or meta.get("media") or []:
        if not isinstance(media, dict):
            continue
        for part in media.get("parts") or []:
            if isinstance(part, dict) and part.get("file"):
                paths.append(norm_path(part["file"]))
        if media.get("file"):
            paths.append(norm_path(media["file"]))
    if meta.get("file"):
        paths.append(norm_path(str(meta["file"])))
    return paths


def _index_ids(rows: Iterable[Dict], fields: Dict[str, str]) -> Dict[Tuple[str, str], Dict]:
    index = {}
    for row in rows:
        for kind, field in fields.items():
            value = row.get(field)
            if value in (None, "", 0, "0"):
                continue
            ident = str(value)
            if kind == "imdb":
                ident = ident.lower()
                if not ident.startswith("tt"):
                    ident = "tt" + ident
            index[(kind, ident)] = row
    return index


def rewrite_path(path: str, mappings: Optional[List[Tuple[str, str]]] = None) -> str:
    text = norm_path(path)
    if not text or not mappings:
        return text
    ordered = sorted(
        ((norm_path(src), norm_path(dst)) for src, dst in mappings if src and dst is not None),
        key=lambda pair: -len(pair[0]),
    )
    for src_n, dst_n in ordered:
        if not src_n:
            continue
        prefix = src_n if src_n == os.sep else src_n + os.sep
        if text == src_n or text.startswith(prefix):
            return norm_path(dst_n.rstrip("/") + text[len(src_n):])
    return text


def match_movie_path(paths: Iterable[str], by_path: Dict[str, Dict],
                     mappings: Optional[List[Tuple[str, str]]] = None) -> Optional[Dict]:
    for path in paths:
        rewritten = rewrite_path(path, mappings)
        hit = by_path.get(rewritten) or by_path.get(os.path.dirname(rewritten))
        if hit is not None:
            return hit
    return None


def match_show_path(paths: Iterable[str], by_path: Dict[str, Dict],
                    mappings: Optional[List[Tuple[str, str]]] = None) -> Optional[Dict]:
    for path in paths:
        rewritten = rewrite_path(path, mappings)
        hit = by_path.get(rewritten)
        if hit is not None:
            return hit
        parent = os.path.dirname(rewritten)
        hit = by_path.get(parent) or by_path.get(os.path.dirname(parent))
        if hit is not None:
            return hit
    return None


def match_movie(meta: Dict, movies: List[Dict], by_id: Optional[Dict] = None,
                by_path: Optional[Dict[str, Dict]] = None,
                mappings: Optional[List[Tuple[str, str]]] = None) -> Optional[Dict]:
    by_id = by_id or _index_ids(movies, {"tmdb": "tmdbId", "imdb": "imdbId"})
    by_path = by_path or movie_paths(movies)
    path_hit = match_movie_path(metadata_paths(meta), by_path, mappings)
    guid_hit = None
    for kind, ident in guids_from_metadata(meta).items():
        guid_hit = by_id.get((kind, ident))
        if guid_hit is not None:
            break
    if path_hit is not None and guid_hit is not None and path_hit is not guid_hit:
        return guid_hit
    return path_hit or guid_hit


def match_show(meta: Dict, series: List[Dict], by_id: Optional[Dict] = None,
               by_path: Optional[Dict[str, Dict]] = None,
               mappings: Optional[List[Tuple[str, str]]] = None) -> Optional[Dict]:
    by_id = by_id or _index_ids(series, {"tvdb": "tvdbId", "imdb": "imdbId", "tmdb": "tmdbId"})
    by_path = by_path or show_paths(series)
    path_hit = match_show_path(metadata_paths(meta), by_path, mappings)
    guid_hit = None
    for kind, ident in guids_from_metadata(meta).items():
        guid_hit = by_id.get((kind, ident))
        if guid_hit is not None:
            break
    if path_hit is not None and guid_hit is not None and path_hit is not guid_hit:
        return guid_hit
    return path_hit or guid_hit


def norm_title(title: str) -> str:
    text = _PUNCT.sub(" ", str(title or "").lower()).strip()
    text = _ARTICLES.sub("", text).strip()
    return re.sub(r"\s+", " ", text)


def _year(value: Any) -> Optional[int]:
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if year else None


def _titles_of(item: Dict) -> List[str]:
    names = [norm_title(item.get("title") or "")]
    for alt in item.get("alternateTitles") or []:
        if isinstance(alt, dict):
            names.append(norm_title(alt.get("title") or ""))
        else:
            names.append(norm_title(str(alt)))
    return [name for name in names if name]


def match_title_year(title: str, year: Any, items: List[Dict]) -> Tuple[Optional[Dict], bool]:
    """Return (hit, ambiguous). Year may differ by one. Ambiguous means more than one hit."""
    wanted = norm_title(title)
    wanted_year = _year(year)
    if not wanted:
        return None, False
    hits = []
    for item in items:
        if wanted not in _titles_of(item):
            continue
        item_year = _year(item.get("year"))
        if wanted_year and item_year and abs(wanted_year - item_year) > 1:
            continue
        hits.append(item)
    if len(hits) == 1:
        return hits[0], False
    if len(hits) > 1 and wanted_year:
        exact = [item for item in hits if _year(item.get("year")) == wanted_year]
        if len(exact) == 1:
            return exact[0], False
    return None, len(hits) > 1


def movie_paths(movies: List[Dict]) -> Dict[str, Dict]:
    index: Dict[str, Dict] = {}
    folder_counts: Dict[str, int] = {}
    for movie in movies:
        folder = norm_path(movie.get("path") or "")
        if folder:
            folder_counts[folder] = folder_counts.get(folder, 0) + 1
    for movie in movies:
        folder = norm_path(movie.get("path") or "")
        if folder and folder_counts.get(folder, 0) == 1:
            index[folder] = movie
        file_path = norm_path(((movie.get("movieFile") or {}).get("path")) or "")
        if file_path:
            index[file_path] = movie
    return index


def show_paths(series: List[Dict]) -> Dict[str, Dict]:
    index = {}
    for show in series:
        folder = norm_path(show.get("path") or "")
        if folder:
            index[folder] = show
    return index
