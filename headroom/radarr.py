"""Radarr 7 client. Radarr 7 still serves the v3 API under /api/v3."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import urllib.parse

from .servarr import ArrClient, ServiceError


def _safe_cover_name(filename: str) -> str:
    name = str(filename or "")
    if not name or "/" in name or "\\" in name or "?" in name or "#" in name or name in (".", ".."):
        raise ServiceError("Radarr", "Invalid poster filename")
    return urllib.parse.quote(name, safe="")


class Radarr(ArrClient):
    def __init__(self, url: str, api_key: str, timeout: float = 20):
        super().__init__("Radarr", url, api_key, timeout)

    def movies(self) -> List[Dict]:
        return list(self.get("/api/v3/movie") or [])

    def collections(self) -> List[Dict]:
        return list(self.get("/api/v3/collection") or [])

    def poster(self, movie_id: int, filename: str = "poster-500.jpg") -> tuple:
        return self.get_bytes("/api/v3/mediacover/%d/%s" % (int(movie_id), _safe_cover_name(filename)))

    def movie_files(self) -> List[Dict]:
        return list(self.get("/api/v3/moviefile") or [])

    def movie(self, movie_id: int) -> Dict:
        return dict(self.get("/api/v3/movie/%d" % int(movie_id)) or {})

    def releases(self, movie_id: int) -> List[Dict]:
        return list(self.get("/api/v3/release", {"movieId": int(movie_id)}) or [])

    def grab(self, guid: str, indexer_id: int) -> Any:
        return self.post("/api/v3/release", {"guid": guid, "indexerId": int(indexer_id)}, timeout=60)

    def delete_movie_file(self, file_id: int) -> Any:
        return self.delete("/api/v3/moviefile/%d" % int(file_id))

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

    def root_folders(self) -> List[Dict]:
        return list(self.get("/api/v3/rootfolder") or [])

    def quality_profiles(self) -> List[Dict]:
        return list(self.get("/api/v3/qualityprofile") or [])

    def add_movie(self, body: Dict) -> Dict:
        return dict(self.post("/api/v3/movie", body) or {})

    def lookup_tmdb(self, tmdb_id) -> Dict:
        return dict(self.get("/api/v3/movie/lookup/tmdb", {"tmdbId": int(tmdb_id)}) or {})

    def lookup(self, term: str) -> List[Dict]:
        return list(self.get("/api/v3/movie/lookup", {"term": term}) or [])

    def downloaded_movies_scan(self) -> Any:
        return self.post("/api/v3/command", {"name": "DownloadedMoviesScan"}, timeout=60)

    def manual_import(self, folder: str, movie_id: Optional[int] = None) -> List[Dict]:
        query: Dict[str, Any] = {
            "folder": folder,
            "filterExistingFiles": "false",
        }
        if movie_id is not None:
            query["movieId"] = int(movie_id)
        return list(self.get("/api/v3/manualimport", query) or [])

    def manual_import_files(self, files: List[Dict]) -> Any:
        return self.post("/api/v3/command", {
            "name": "ManualImport",
            "files": files,
            "importMode": "move",
        }, timeout=60)

    def delete_movie(self, movie_id: int) -> Any:
        return self.delete("/api/v3/movie/%d" % int(movie_id), {
            "deleteFiles": "true",
            "addImportExclusion": "true",
        })
