"""Tautulli API v2 client. The API key is sent as the apikey query parameter."""

from __future__ import annotations

import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .redact import scrub
from .servarr import ServiceError, request_bytes, request_json

PAGE = 500


class Tautulli:
    def __init__(self, url: str, api_key: str, timeout: float = 20):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def cmd(self, command: str, **params: Any) -> Any:
        query = {"apikey": self.api_key, "cmd": command}
        for key, value in params.items():
            if value is not None:
                query[key] = value
        url = self.url + "/api/v2?" + urllib.parse.urlencode(query)
        payload = request_json("Tautulli", url, timeout=self.timeout,
                               secrets=(self.api_key,))
        response = (payload or {}).get("response") or {}
        if response.get("result") != "success":
            message = scrub(str(response.get("message") or "Tautulli request failed"), (self.api_key,))
            low = message.lower()
            if any(tok in low for tok in ("apikey", "api key", "invalid api", "unauthorized", "authentication")):
                status = 401
            elif any(tok in low for tok in ("unreachable", "connection", "timeout", "unable to connect")):
                status = 502
            else:
                status = 400
            raise ServiceError("Tautulli", "Tautulli: %s" % message, status=status)
        return response.get("data")

    def libraries(self) -> List[Dict]:
        data = self.cmd("get_libraries")
        return list(data or [])

    def library_media(self, section_id: Any, media_type: Optional[str] = None) -> List[Dict]:
        rows = []  # type: List[Dict]
        start = 0
        while True:
            data = self.cmd(
                "get_library_media_info",
                section_id=section_id,
                start=start,
                length=PAGE,
                media_type=media_type,
            ) or {}
            chunk = list(data.get("data") or [])
            rows.extend(chunk)
            total = int(data.get("recordsFiltered") or data.get("recordsTotal") or 0)
            start += len(chunk)
            if not chunk or (total and start >= total) or len(chunk) < PAGE:
                break
        return rows

    def history(self, known_ids: Optional[set] = None, max_pages: Optional[int] = None,
                length: int = PAGE, start: int = 0) -> List[Dict]:
        """Newest plays first. Stop at the first row already stored, unless known_ids is None."""
        rows = []  # type: List[Dict]
        pages = 0
        page_size = max(1, int(length))
        while True:
            data = self.cmd(
                "get_history",
                start=start,
                length=page_size,
                grouping=0,
                order_column="date",
                order_dir="desc",
            ) or {}
            chunk = list(data.get("data") or [])
            stop = False
            for row in chunk:
                if known_ids is not None and _history_key(row) in known_ids:
                    stop = True
                    break
                rows.append(row)
            total = int(data.get("recordsFiltered") or data.get("recordsTotal") or 0)
            start += len(chunk)
            pages += 1
            if stop or not chunk or (total and start >= total) or len(chunk) < page_size:
                break
            if max_pages is not None and pages >= max_pages:
                break
        return rows

    def history_page_total(self, start: int, length: int) -> Tuple[List[Dict], int]:
        data = self.cmd(
            "get_history", start=start, length=length, grouping=0,
            order_column="date", order_dir="desc",
        ) or {}
        return list(data.get("data") or []), int(data.get("recordsFiltered") or data.get("recordsTotal") or 0)

    def history_for(self, rating_key: Any, show: bool = False, length: int = 200) -> List[Dict]:
        params = {
            "grouping": 0,
            "order_column": "date",
            "order_dir": "desc",
            "length": length,
        }
        if show:
            params["grandparent_rating_key"] = rating_key
        else:
            params["rating_key"] = rating_key
        data = self.cmd("get_history", **params) or {}
        if isinstance(data, dict):
            return list(data.get("data") or [])
        return list(data or [])

    def users(self) -> List[Dict]:
        data = self.cmd("get_users")
        if isinstance(data, dict):
            data = data.get("data") or []
        rows = list(data or [])
        if rows and all(row.get("last_seen") in (None, "") for row in rows):
            table = self.cmd("get_users_table", length=PAGE) or {}
            if isinstance(table, dict):
                rows = list(table.get("data") or rows)
        return rows

    def metadata(self, rating_key: Any) -> Optional[Dict]:
        """Return metadata, or None when this one item cannot be read.

        A missing Plex item is not a service-wide failure. Timeouts and 5xx still raise.
        """
        try:
            data = self.cmd("get_metadata", rating_key=rating_key)
        except ServiceError as exc:
            if exc.status and exc.status >= 500:
                raise
            if exc.status in (400, 404) or "metadata" in str(exc).lower():
                return None
            raise
        if not data:
            return None
        return dict(data)

    def poster(self, img: str, width: int = 300, height: int = 450) -> tuple:
        query = urllib.parse.urlencode({
            "apikey": self.api_key,
            "cmd": "pms_image_proxy",
            "img": img,
            "width": width,
            "height": height,
        })
        url = self.url + "/api/v2?" + query
        return request_bytes("Tautulli", url, timeout=self.timeout,
                             secrets=(self.api_key,))


def _history_key(row: Dict) -> str:
    if row.get("id") not in (None, ""):
        return "id:%s" % row["id"]
    if row.get("row_id") not in (None, ""):
        return "row:%s" % row["row_id"]
    return "d:%s:%s:%s" % (row.get("date") or 0, row.get("rating_key") or "",
                           row.get("user") or row.get("friendly_name") or "")
