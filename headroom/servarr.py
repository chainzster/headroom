"""Small JSON HTTP helpers for Tautulli, Sonarr and Radarr.

API keys are sent on the request and never copied into error messages.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from .redact import scrub, scrub_url

_CALLS = threading.local()
_MAX_ERROR_BYTES = 64 * 1024
_DEFAULT_MAX_BYTES = 64 * 1024 * 1024
_RETRY_STATUSES = (502, 503, 504)
_SECRET_HEADERS = ("x-api-key", "x-plex-token", "authorization", "cookie")


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    port = parts.port
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80
    return (parts.scheme.lower(), (parts.hostname or "").lower(), port)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme.lower() not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, "Blocked redirect to non-HTTP URL", headers, fp)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        if _origin(req.full_url) != _origin(newurl):
            for header_name in list(new_req.headers.keys()):
                if header_name.lower() in _SECRET_HEADERS:
                    del new_req.headers[header_name]
            for header_name in list(new_req.unredirected_hdrs.keys()):
                if header_name.lower() in _SECRET_HEADERS:
                    del new_req.unredirected_hdrs[header_name]
        return new_req


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _check_http_url(service: str, url: str) -> None:
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ServiceError(service, "Invalid %s URL scheme (only http and https are allowed)" % service)


def _open(req: urllib.request.Request, timeout: float):
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return _OPENER.open(req, timeout=timeout)


_ORIG_URLOPEN = urllib.request.urlopen


def begin_count() -> None:
    _CALLS.n = 0


def note_call() -> None:
    if hasattr(_CALLS, "n"):
        _CALLS.n += 1


def call_count() -> int:
    return int(getattr(_CALLS, "n", 0))


class ServiceError(RuntimeError):
    """A configured service could not be reached or returned an error."""

    def __init__(self, service: str, message: str, status: Optional[int] = None):
        self.service = service
        self.status = status
        super().__init__(message)


def _join(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def _read_limited(stream, max_bytes: int) -> bytes:
    try:
        raw = stream.read(max_bytes + 1)
    except TypeError:
        raw = stream.read()
    if len(raw) > max_bytes:
        raise ValueError("response body exceeds %d bytes" % max_bytes)
    return raw


def _http_error_detail(exc: urllib.error.HTTPError, secrets: tuple = ()) -> str:
    try:
        raw = exc.read(_MAX_ERROR_BYTES)
    except TypeError:
        try:
            raw = exc.read()[:_MAX_ERROR_BYTES]
        except Exception:
            return ""
    except Exception:
        return ""
    if not raw:
        return ""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return ""
    detail = ""
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("message", "error", "description", "title"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                detail = val.strip()
                break
    elif isinstance(parsed, list):
        parts = []
        for item in parsed:
            if isinstance(item, dict):
                msg = item.get("errorMessage") or item.get("message") or ""
                if isinstance(msg, str) and msg.strip():
                    parts.append(msg.strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        detail = "; ".join(parts[:3])
    elif not text.lstrip().startswith("<"):
        detail = text.splitlines()[0].strip()
    detail = scrub(detail, secrets)
    if len(detail) > 200:
        detail = detail[:197].rstrip() + "..."
    return detail


def request_json(service: str, url: str, *, method: str = "GET",
                 headers: Optional[Dict[str, str]] = None,
                 body: Any = None, timeout: float = 30,
                 secrets: tuple = (), max_bytes: int = _DEFAULT_MAX_BYTES) -> Any:
    _check_http_url(service, url)
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    safe = scrub_url(url, secrets)
    attempts = 2 if method.upper() == "GET" else 1
    raw = b""
    for attempt in range(attempts):
        note_call()
        try:
            with _open(req, timeout=timeout) as resp:
                raw = _read_limited(resp, max_bytes)
            break
        except ValueError:
            raise ServiceError(service, "%s response exceeded size limit" % service) from None
        except urllib.error.HTTPError as exc:
            if attempt + 1 < attempts and exc.code in _RETRY_STATUSES:
                time.sleep(0.25)
                continue
            detail = _http_error_detail(exc, secrets)
            msg = "%s returned HTTP %d: %s" % (service, exc.code, detail) if detail else "%s returned HTTP %d" % (service, exc.code)
            raise ServiceError(service, msg, status=exc.code) from None
        except urllib.error.URLError as exc:
            if attempt + 1 < attempts:
                time.sleep(0.25)
                continue
            reason = getattr(exc, "reason", exc)
            raise ServiceError(
                service, "Could not reach %s at %s: %s" % (service, safe, scrub(str(reason), secrets))
            ) from None
        except OSError as exc:
            if attempt + 1 < attempts and isinstance(exc, ConnectionResetError):
                time.sleep(0.25)
                continue
            raise ServiceError(
                service, "Could not reach %s at %s: %s" % (service, safe, scrub(str(exc), secrets))
            ) from None
    if len(raw) > max_bytes:
        raise ServiceError(service, "%s response exceeded size limit" % service)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ServiceError(service, "%s sent a reply that is not JSON" % service) from None


def request_bytes(service: str, url: str, *, method: str = "GET",
                  headers: Optional[Dict[str, str]] = None,
                  timeout: float = 30, secrets: tuple = (),
                  max_bytes: Optional[int] = None,
                  allow_redirects: bool = True) -> tuple:
    _check_http_url(service, url)
    req = urllib.request.Request(url, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    safe = scrub_url(url, secrets)
    limit = _DEFAULT_MAX_BYTES if max_bytes is None else int(max_bytes)
    note_call()
    try:
        if not allow_redirects and urllib.request.urlopen is _ORIG_URLOPEN:
            opener = urllib.request.build_opener(_NoRedirectHandler())
            cm = opener.open(req, timeout=timeout)
        else:
            cm = _open(req, timeout=timeout)
        with cm as resp:
            raw = _read_limited(resp, limit)
            ctype = resp.headers.get("Content-Type") or "application/octet-stream"
    except ValueError:
        raise ServiceError(service, "%s response exceeded size limit" % service) from None
    except urllib.error.HTTPError as exc:
        detail = _http_error_detail(exc, secrets)
        msg = "%s returned HTTP %d: %s" % (service, exc.code, detail) if detail else "%s returned HTTP %d" % (service, exc.code)
        raise ServiceError(service, msg, status=exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ServiceError(
            service, "Could not reach %s at %s: %s" % (service, safe, scrub(str(reason), secrets))
        ) from None
    if len(raw) > limit:
        raise ServiceError(service, "%s response exceeded size limit" % service)
    return raw, ctype


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(newurl, code, "Redirect blocked", headers, fp)


class ArrClient:
    """Sonarr or Radarr, both of which speak /api/v3 with X-Api-Key."""

    def __init__(self, service: str, url: str, api_key: str, timeout: float = 20):
        self.service = service
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def get_bytes(self, path: str) -> tuple:
        return request_bytes(self.service, _join(self.url, path),
                             headers=self._headers(), timeout=self.timeout,
                             secrets=(self.api_key,))

    def get(self, path: str, query: Optional[Dict[str, Any]] = None) -> Any:
        url = _join(self.url, path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return request_json(self.service, url, headers=self._headers(),
                            timeout=self.timeout, secrets=(self.api_key,))

    def post(self, path: str, body: Any, timeout: Optional[float] = None) -> Any:
        return request_json(self.service, _join(self.url, path), method="POST",
                            headers=self._headers(), body=body,
                            timeout=self.timeout if timeout is None else timeout,
                            secrets=(self.api_key,))

    def put(self, path: str, body: Any) -> Any:
        return request_json(self.service, _join(self.url, path), method="PUT",
                            headers=self._headers(), body=body,
                            timeout=self.timeout, secrets=(self.api_key,))

    def delete(self, path: str, query: Optional[Dict[str, Any]] = None) -> Any:
        url = _join(self.url, path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return request_json(self.service, url, method="DELETE",
                            headers=self._headers(), timeout=self.timeout,
                            secrets=(self.api_key,))
