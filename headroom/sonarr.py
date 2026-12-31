"""Sonarr v3/v4 client. Both serve the API under /api/v3."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import urllib.parse

from .servarr import ArrClient, ServiceError


def _safe_cover_name(filename: str) -> str:
    name = str(filename or "")
    if not name or "/" in name or "\\" in name or "?" in name or "#" in name or name in (".", ".."):
        raise ServiceError("Sonarr", "Invalid poster filename")
    return urllib.parse.quote(name, safe="")


class Sonarr(ArrClient):
    def __init__(self, url: str, api_key: str, timeout: float = 20):
        super().__init__("Sonarr", url, api_key, timeout)

    def series(self) -> List[Dict]:
        return list(self.get("/api/v3/series", {"includeSeasonImages": "true"}) or [])

    def poster(self, series_id: int, filename: str = "poster-500.jpg") -> tuple:
        return self.get_bytes("/api/v3/mediacover/%d/%s" % (int(series_id), _safe_cover_name(filename)))

    def series_one(self, series_id: int) -> Dict:
        return dict(self.get("/api/v3/series/%d" % int(series_id)) or {})

    def episode_files(self, series_id: int) -> List[Dict]:
        return list(self.get("/api/v3/episodefile", {"seriesId": int(series_id)}) or [])

    def update_series(self, series: Dict) -> Any:
        return self.put("/api/v3/series/%d" % int(series["id"]), series)

    def releases(self, episode_id: Optional[int] = None, series_id: Optional[int] = None,
                 season_number: Optional[int] = None) -> List[Dict]:
        query = {}
        if episode_id is not None:
            query["episodeId"] = int(episode_id)
        if series_id is not None:
            query["seriesId"] = int(series_id)
        if season_number is not None:
            query["seasonNumber"] = int(season_number)
        return list(self.get("/api/v3/release", query) or [])

    def grab(self, guid: str, indexer_id: int) -> Any:
        return self.post("/api/v3/release", {"guid": guid, "indexerId": int(indexer_id)}, timeout=60)

    def episodes(self, series_id: int, include_file: bool = False) -> List[Dict]:
        query = {"seriesId": int(series_id)}
        if include_file:
            query["includeEpisodeFile"] = "true"
        rows = list(self.get("/api/v3/episode", query) or [])
        if include_file:
            return attach_episode_files(self, series_id, rows)
        return rows

    def queue(self) -> List[Dict]:
        page_size = 200
        records: List[Dict] = []
        for page in range(1, 21):
            query: Dict[str, Any] = {"pageSize": page_size}
            if page > 1:
                query["page"] = page
            data = self.get("/api/v3/queue", query) or {}
            if not isinstance(data, dict):
                return list(data or [])
            chunk = list(data.get("records") or [])
            records.extend(chunk)
            total = int(data.get("totalRecords") or 0)
            if not chunk or len(chunk) < page_size or (total and len(records) >= total):
                break
        return records

    def delete_episode_file(self, file_id: int) -> Any:
        return self.delete("/api/v3/episodefile/%d" % int(file_id))

    def delete_series(self, series_id: int) -> Any:
        return self.delete("/api/v3/series/%d" % int(series_id), {
            "deleteFiles": "true",
            "addImportListExclusion": "true",
        })

    def lookup(self, term: str) -> List[Dict]:
        return list(self.get("/api/v3/series/lookup", {"term": term}) or [])

    def add_series(self, body: Dict) -> Dict:
        return dict(self.post("/api/v3/series", body) or {})

    def root_folders(self) -> List[Dict]:
        return list(self.get("/api/v3/rootfolder") or [])

    def language_profiles(self) -> List[Dict]:
        # Sonarr v3 requires a language profile. Sonarr v4 removed this endpoint.
        return list(self.get("/api/v3/languageprofile") or [])

    def quality_profiles(self) -> List[Dict]:
        return list(self.get("/api/v3/qualityprofile") or [])

    def downloaded_episodes_scan(self) -> Any:
        return self.post("/api/v3/command", {"name": "DownloadedEpisodesScan"}, timeout=60)

    def rescan(self, series_id: int) -> Any:
        return self.post("/api/v3/command", {"name": "RescanSeries", "seriesId": int(series_id)})

    def manual_import(self, folder: str, series_id: int) -> List[Dict]:
        return list(self.get("/api/v3/manualimport", {
            "folder": folder,
            "seriesId": int(series_id),
            "filterExistingFiles": "false",
        }) or [])

    def manual_import_files(self, files: List[Dict]) -> Any:
        return self.post("/api/v3/command", {
            "name": "ManualImport",
            "files": files,
            "importMode": "move",
        }, timeout=60)


def attach_episode_files(sonarr: Any, series_id: int, episodes: List[Dict]) -> List[Dict]:
    """Attach episodeFile dicts on Sonarr v3 where includeEpisodeFile is ignored."""
    needs_join = any(
        int(ep.get("episodeFileId") or 0) > 0 and not ep.get("episodeFile")
        for ep in episodes or []
    )
    if not needs_join or not hasattr(sonarr, "episode_files"):
        return list(episodes or [])
    files = sonarr.episode_files(int(series_id)) or []
    by_id = {
        int(row["id"]): row
        for row in files
        if isinstance(row, dict) and row.get("id") is not None
    }
    if not by_id:
        return list(episodes or [])
    out = []
    for ep in episodes or []:
        if not ep.get("episodeFile"):
            fid = int(ep.get("episodeFileId") or 0)
            if fid and fid in by_id:
                ep = dict(ep)
                ep["episodeFile"] = by_id[fid]
        out.append(ep)
    return out
