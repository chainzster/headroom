"""Talk to Transmission's RPC interface.

`session-get` and `torrent-get` are used to find leftover downloads.
`torrent-remove` is used only when a library removal asks for the matching
torrent to go with the files.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Union

from .redact import scrub, scrub_url

SETTINGS_CANDIDATES = (
    "~/.config/transmission-daemon/settings.json",
    "~/.config/transmission/settings.json",
)


class TransmissionError(RuntimeError):
    pass


def detect_url(candidates=SETTINGS_CANDIDATES) -> Optional[str]:
    """Build the RPC URL from Transmission's own settings.json, if found."""
    for cand in candidates:
        path = os.path.expanduser(cand)
        try:
            with open(path, encoding="utf-8") as fh:
                settings = json.load(fh)
        except (OSError, ValueError):
            continue
        port = settings.get("rpc-port")
        if not port:
            continue
        bind = str(settings.get("rpc-bind-address") or "127.0.0.1").strip()
        if bind in ("0.0.0.0", "::", ""):
            bind = "127.0.0.1"
        if ":" in bind and not bind.startswith("["):
            bind = "[%s]" % bind
        rpc_url = (settings.get("rpc-url") or "/transmission/").strip("/")
        base = "/%s/" % rpc_url if rpc_url else "/"
        return "http://%s:%d%srpc" % (bind, int(port), base)
    return None


class Client:
    def __init__(self, url: str, username: str = "", password: str = "",
                 timeout: float = 30):
        self.url = url
        self.timeout = timeout
        self.session_id = ""
        self._lock = threading.Lock()
        self.auth = None
        self._secrets = tuple(s for s in (password,) if s)
        if username or password:
            token = base64.b64encode(("%s:%s" % (username, password)).encode()).decode()
            self.auth = "Basic " + token
            self._secrets = self._secrets + (token, self.auth)

    def call(self, method: str, arguments: Optional[Dict] = None) -> Dict:
        scheme = urllib.parse.urlsplit(self.url).scheme.lower()
        if scheme not in ("http", "https"):
            raise TransmissionError("Invalid Transmission URL scheme (only http and https are allowed)")
        safe_url = scrub_url(self.url, self._secrets)
        body = json.dumps({"method": method, "arguments": arguments or {}}).encode()
        # The first request (and any after a daemon restart) is answered with
        # 409 and a session id to repeat the request with.
        for _ in range(2):
            with self._lock:
                session_id = self.session_id
            req = urllib.request.Request(self.url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("X-Transmission-Session-Id", session_id)
            if self.auth:
                req.add_header("Authorization", self.auth)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 409 and exc.headers.get("X-Transmission-Session-Id"):
                    with self._lock:
                        self.session_id = exc.headers["X-Transmission-Session-Id"]
                    continue
                if exc.code == 401:
                    raise TransmissionError("Transmission rejected the username or password")
                raise TransmissionError("Transmission returned HTTP %d" % exc.code)
            except (urllib.error.URLError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                raise TransmissionError("Could not reach Transmission at %s: %s"
                                        % (safe_url, scrub(str(reason), self._secrets)))
            except ValueError:
                raise TransmissionError("Transmission sent a reply that is not JSON")
        else:
            raise TransmissionError("Transmission kept rejecting the session id")
        if data.get("result") != "success":
            raise TransmissionError("Transmission: %s" % scrub(str(data.get("result")), self._secrets))
        return data.get("arguments") or {}


def _norm(path: str) -> str:
    if not path:
        return ""
    return os.path.realpath(os.path.expanduser(path))


@dataclass
class Snapshot:
    """What Transmission owns, as absolute real paths."""
    torrents: int = 0
    claimed: Set[str] = field(default_factory=set)       # top-level data paths
    download_dirs: Set[str] = field(default_factory=set)  # where to look for leftovers


def snapshot(client: Client, extra_dirs: List[str] = ()) -> Snapshot:
    session = client.call("session-get", {"fields": [
        "download-dir", "incomplete-dir", "incomplete-dir-enabled"]})
    torrents = client.call("torrent-get", {"fields": ["name", "downloadDir"]})
    torrents = torrents.get("torrents") or []

    snap = Snapshot(torrents=len(torrents))
    incomplete = None
    if session.get("incomplete-dir-enabled") and session.get("incomplete-dir"):
        incomplete = _norm(session["incomplete-dir"])
        if incomplete:
            snap.download_dirs.add(incomplete)
    if session.get("download-dir"):
        dd = _norm(session["download-dir"])
        if dd:
            snap.download_dirs.add(dd)
    for d in extra_dirs:
        nd = _norm(d)
        if nd:
            snap.download_dirs.add(nd)

    for t in torrents:
        name, ddir = t.get("name"), t.get("downloadDir")
        if not name or not ddir:
            continue
        ddir = _norm(ddir)
        if not ddir:
            continue
        snap.download_dirs.add(ddir)
        for base in filter(None, (ddir, incomplete)):
            # Incomplete files carry a .part suffix when rename-partial-files is on.
            snap.claimed.add(os.path.join(base, name))
            snap.claimed.add(os.path.join(base, name + ".part"))
    return snap


def list_torrents(client: Client) -> List[Dict]:
    """Torrents with the paths and hash used to match a library file."""
    data = client.call("torrent-get", {"fields": [
        "id", "hashString", "name", "downloadDir", "files"]})
    out = []
    for torrent in data.get("torrents") or []:
        folder = _norm(torrent.get("downloadDir") or "")
        paths = []
        file_paths = []
        name = torrent.get("name") or ""
        if folder and name:
            paths.append(_norm(os.path.join(folder, name)))
        for item in torrent.get("files") or []:
            rel = item.get("name") or ""
            if folder and rel:
                full = _norm(os.path.join(folder, rel))
                if full:
                    paths.append(full)
                    file_paths.append(full)
        out.append({
            "id": torrent.get("id"),
            "hash": (torrent.get("hashString") or "").lower(),
            "name": name,
            "download_dir": folder,
            "paths": paths,
            "files": file_paths,
        })
    return out


def remove_torrents(client: Client, ids: List[Union[int, str]], delete_data: bool = True) -> None:
    """Remove torrents (by hashString or id) and, by default, their local data."""
    if not ids:
        return
    client.call("torrent-remove", {"ids": list(ids), "delete-local-data": bool(delete_data)})


def _folder_title(name: str) -> str:
    from . import match
    text = match.norm_title(name)
    return re.sub(r"\s+(?:19|20)\d{2}$", "", text).strip()


def _absolute(path: str, root: str = "") -> str:
    text = str(path or "")
    if not text:
        return ""
    if root and not os.path.isabs(text):
        text = os.path.join(root, text)
    return os.path.realpath(text)


def without_library(items: List[Dict], guard: Optional[Dict] = None,
                    root: str = "") -> List[Dict]:
    """Drop leftovers that are library content or a hardlink of library files.

    Library content includes Sonarr and Radarr paths, Plex section roots, and
    file paths Plex knows about. A download stays listed when its files are
    not in the library, even if it shares a title with a library item.
    `root` is the scan root. Cached reports store leftover paths relative to
    that root, while library paths are absolute.
    """
    if guard is None:
        return items
    if not (guard.get("paths") or guard.get("inodes")):
        return list(items)
    lib_set = {_absolute(path) for path in guard.get("paths") or [] if path}
    lib_set.discard("")
    inodes = set(guard.get("inodes") or [])

    def _in_lib(candidate: str) -> bool:
        cur = candidate
        while cur:
            if cur in lib_set:
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return False

    kept = []
    for item in items:
        path = _absolute(item.get("path") or "", root)
        if path and _in_lib(path):
            continue
        if _library_share(path, inodes) >= 0.95:
            continue
        kept.append(item)
    return kept


def _library_share(path: str, inodes: set) -> float:
    """Share of this file or folder whose bytes are library hardlinks."""
    if not inodes or not path or not os.path.exists(path):
        return 0.0
    total = 0
    shared = 0
    if os.path.isdir(path):
        targets = []
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in filenames:
                targets.append(os.path.join(dirpath, name))
    else:
        targets = [path]
    for target in targets:
        try:
            info = os.stat(target, follow_symlinks=False)
        except OSError:
            continue
        size = int(info.st_size or 0)
        total += size
        if (info.st_dev, info.st_ino) in inodes:
            shared += size
    if total <= 0:
        return 0.0
    return shared / float(total)


def find_leftovers(entries: Dict[str, List], snap: Snapshot,
                   before: float) -> List[Dict]:
    """Entries of the download folders that no torrent owns.

    `entries` maps a download folder to [name, is_dir, bytes, freeable, mtime]
    rows, as produced by the scanner. An entry is kept if it is a torrent's
    data, contains another download folder or torrent, or changed after
    `before` (the moment the torrent list was read), so a torrent added
    during the scan is not reported.
    """
    keep = set(snap.claimed)
    for p in list(snap.claimed) + list(snap.download_dirs):
        parent = os.path.dirname(p)
        while parent and parent not in keep:
            keep.add(parent)
            if parent == os.path.dirname(parent):
                break
            parent = os.path.dirname(parent)
    out = []
    for folder, rows in entries.items():
        base = _norm(folder)
        for name, is_dir, size, freeable, mtime in rows:
            path = os.path.join(base, name)
            if path in keep or path in snap.download_dirs or mtime >= before:
                continue
            out.append({"path": path, "is_dir": is_dir, "bytes": size or 0,
                        "freeable": freeable or 0, "mtime": int(mtime)})
    out.sort(key=lambda x: x["bytes"], reverse=True)
    return out
