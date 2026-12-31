"""Regression tests for live bugs (items 1-5) and full end-to-end action audit (item 6).

Spins up real local HTTP servers that faithfully mimic:
- Sonarr v3.0.10 (ignores includeEpisodeFile=true, returns episodeFileId only)
- Sonarr v4 (embeds episodeFile when includeEpisodeFile=true)
- Radarr (returns HTTP 500 JSON when manualimport receives movieId for a missing folder,
  returns HTTP 200 when queried by folder without movieId)
- Plex refresh endpoint
- Transmission RPC (tracks torrent-remove order and delete-local-data)
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import socketserver
import textwrap
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from headroom import __version__, fixes, library, removal, replace, tvfiles
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.radarr import Radarr
from headroom.servarr import ServiceError
from headroom.sonarr import Sonarr
from headroom.storage import Store

GiB = 1024 ** 3


def _touch(path: Path, size: int = 32) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return str(path)


class _FakeMediaServers:
    """Thread-backed local HTTP servers mimicking Sonarr v3/v4, Radarr, Plex, Transmission."""

    def __init__(self, tmp_path: Path, sonarr_mode: str = "v3"):
        self.tmp_path = tmp_path
        self.sonarr_mode = sonarr_mode  # "v3" or "v4"
        self.events = []
        self.movies = {}
        self.series = {}
        self.episodes = {}       # series_id -> list of episode dicts (without episodeFile)
        self.episode_files = {}  # series_id -> list of episodeFile dicts
        self.radarr_releases = {}
        self.sonarr_releases = {}
        self.torrents = []
        self.root_movies = str(tmp_path / "Movies")
        self.root_tv = str(tmp_path / "TV")
        self.plex_refreshes = []
        self.next_movie_id = 500
        self.next_series_id = 600
        self.manual_import_reject = {}  # path -> reason
        self.manual_import_fail_500 = set()

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code: int, payload):
                raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def _read_json(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                return json.loads(raw.decode("utf-8")) if raw else {}

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                parent.events.append(("GET", path, qs))

                # Tautulli
                if path == "/tautulli/api/v2":
                    cmd = qs.get("cmd", "")
                    data = {"data": []} if cmd in ("get_history", "get_library_media_info") else []
                    self._send(200, {"response": {"result": "success", "data": data}})
                    return

                # Plex refresh
                if path.startswith("/library/sections/") and path.endswith("/refresh"):
                    parent.plex_refreshes.append((path, qs.get("path", "")))
                    self._send(200, {"ok": True})
                    return

                # Radarr
                if path == "/radarr/api/v3/movie":
                    self._send(200, list(parent.movies.values()))
                    return
                if path.startswith("/radarr/api/v3/movie/lookup/tmdb"):
                    tmdb = int(qs.get("tmdbId") or 0)
                    self._send(200, {"title": "Added Film", "tmdbId": tmdb, "year": 2024})
                    return
                if path.startswith("/radarr/api/v3/movie/"):
                    mid = int(path.rsplit("/", 1)[1])
                    self._send(200, parent.movies.get(mid) or {})
                    return
                if path == "/radarr/api/v3/rootfolder":
                    self._send(200, [{"id": 1, "path": parent.root_movies}])
                    return
                if path == "/radarr/api/v3/qualityprofile":
                    self._send(200, [{"id": 4, "name": "HD-1080p"}])
                    return
                if path == "/radarr/api/v3/release":
                    mid = int(qs.get("movieId") or 0)
                    self._send(200, parent.radarr_releases.get(mid, []))
                    return
                if path == "/radarr/api/v3/manualimport":
                    folder = qs.get("folder", "")
                    if folder in parent.manual_import_fail_500:
                        self._send(500, {"message": "Folder '%s' failed scan" % folder})
                        return
                    if "movieId" in qs:
                        mid = int(qs["movieId"])
                        movie = parent.movies.get(mid) or {}
                        dest = movie.get("path") or ""
                        if dest and not os.path.isdir(dest):
                            # Faithful live Radarr behaviour: HTTP 500 when destination folder doesn't exist
                            self._send(500, {"message": "Folder '%s' does not exist" % dest})
                            return
                    # Return matching files under folder (or exact file)
                    candidates = []
                    if os.path.isfile(folder):
                        targets = [folder]
                    elif os.path.isdir(folder):
                        targets = [
                            os.path.join(folder, name)
                            for name in sorted(os.listdir(folder))
                            if os.path.isfile(os.path.join(folder, name))
                        ]
                    else:
                        targets = []
                    for fpath in targets:
                        rej = parent.manual_import_reject.get(fpath)
                        candidates.append({
                            "path": fpath,
                            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1, "real": 0}},
                            "languages": [{"id": 1, "name": "English"}],
                            "releaseGroup": "GRP",
                            "downloadId": "",
                            "indexerFlags": 0,
                            "rejections": [{"reason": rej}] if rej else [],
                        })
                    self._send(200, candidates)
                    return

                # Sonarr
                if path == "/sonarr/api/v3/series":
                    self._send(200, list(parent.series.values()))
                    return
                if path == "/sonarr/api/v3/series/lookup":
                    term = qs.get("term", "")
                    tvdb = int(term.split(":", 1)[1]) if term.startswith("tvdb:") else 77777
                    self._send(200, [{"title": "Solar System", "tvdbId": tvdb, "year": 2024}])
                    return
                if path.startswith("/sonarr/api/v3/series/"):
                    sid = int(path.rsplit("/", 1)[1])
                    self._send(200, parent.series.get(sid) or {})
                    return
                if path == "/sonarr/api/v3/episode":
                    sid = int(qs.get("seriesId") or 0)
                    eps = [dict(e) for e in parent.episodes.get(sid, [])]
                    if parent.sonarr_mode == "v4" and qs.get("includeEpisodeFile") == "true":
                        by_id = {int(f["id"]): f for f in parent.episode_files.get(sid, [])}
                        for ep in eps:
                            fid = int(ep.get("episodeFileId") or 0)
                            if fid in by_id:
                                ep["episodeFile"] = by_id[fid]
                    # In v3 mode, includeEpisodeFile is ignored (exact Sonarr 3.0.10 behaviour)
                    self._send(200, eps)
                    return
                if path == "/sonarr/api/v3/episodefile":
                    sid = int(qs.get("seriesId") or 0)
                    self._send(200, list(parent.episode_files.get(sid, [])))
                    return
                if path == "/sonarr/api/v3/rootfolder":
                    self._send(200, [{"id": 1, "path": parent.root_tv}])
                    return
                if path == "/sonarr/api/v3/qualityprofile":
                    self._send(200, [{"id": 3, "name": "HD-1080p"}])
                    return
                if path == "/sonarr/api/v3/release":
                    if "episodeId" in qs:
                        key = ("ep", int(qs["episodeId"]))
                    else:
                        key = ("season", int(qs.get("seriesId") or 0), int(qs.get("seasonNumber") or 0))
                    self._send(200, parent.sonarr_releases.get(key, []))
                    return
                if path == "/sonarr/api/v3/manualimport":
                    folder = qs.get("folder", "")
                    sid = int(qs.get("seriesId") or 0)
                    candidates = []
                    if os.path.isdir(folder):
                        for name in sorted(os.listdir(folder)):
                            fpath = os.path.join(folder, name)
                            if os.path.isfile(fpath):
                                candidates.append({
                                    "path": fpath,
                                    "series": {"id": sid},
                                    "episodes": [{"id": 9001, "seasonNumber": 1, "episodeNumber": 2}],
                                    "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
                                    "languages": [{"id": 1, "name": "English"}],
                                    "releaseGroup": "GRP",
                                    "downloadId": "",
                                    "indexerFlags": 0,
                                    "rejections": [],
                                })
                    self._send(200, candidates)
                    return

                self._send(404, {"message": "Not found: " + path})

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                parent.events.append(("POST", path, body))

                # Transmission RPC
                if path == "/transmission/rpc":
                    method = body.get("method")
                    if method == "torrent-get":
                        self._send(200, {"result": "success", "arguments": {"torrents": list(parent.torrents)}})
                        return
                    if method == "torrent-remove":
                        args = body.get("arguments") or {}
                        ids = set(args.get("ids") or [])
                        delete_data = bool(args.get("delete-local-data"))
                        parent.events.append(("TRANSMISSION_REMOVE", sorted(ids), delete_data))
                        parent.torrents = [t for t in parent.torrents if t["id"] not in ids]
                        self._send(200, {"result": "success", "arguments": {}})
                        return

                # Radarr
                if path == "/radarr/api/v3/movie":
                    mid = parent.next_movie_id
                    parent.next_movie_id += 1
                    row = dict(body)
                    row["id"] = mid
                    row["hasFile"] = False
                    row["path"] = os.path.join(body.get("rootFolderPath") or parent.root_movies, "%s (%s)" % (body.get("title"), body.get("year")))
                    parent.movies[mid] = row
                    self._send(201, row)
                    return
                if path == "/radarr/api/v3/command":
                    if body.get("name") == "ManualImport":
                        for f in body.get("files") or []:
                            mid = int(f["movieId"])
                            if mid in parent.movies:
                                parent.movies[mid]["hasFile"] = True
                                parent.movies[mid]["movieFile"] = {"path": f["path"]}
                    self._send(201, {"id": 1, "name": body.get("name")})
                    return
                if path == "/radarr/api/v3/release":
                    self._send(201, {"ok": True, "guid": body.get("guid")})
                    return

                # Sonarr
                if path == "/sonarr/api/v3/series":
                    sid = parent.next_series_id
                    parent.next_series_id += 1
                    row = dict(body)
                    row["id"] = sid
                    parent.series[sid] = row
                    self._send(201, row)
                    return
                if path == "/sonarr/api/v3/command":
                    self._send(201, {"id": 2, "name": body.get("name")})
                    return
                if path == "/sonarr/api/v3/release":
                    self._send(201, {"ok": True, "guid": body.get("guid")})
                    return

                self._send(404, {"message": "Not found: " + path})

            def do_PUT(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                parent.events.append(("PUT", path, body))
                if path.startswith("/sonarr/api/v3/series/"):
                    sid = int(path.rsplit("/", 1)[1])
                    parent.series[sid] = body
                    self._send(200, body)
                    return
                self._send(404, {"message": "Not found: " + path})

            def do_DELETE(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                parent.events.append(("DELETE", path, qs))
                if path.startswith("/radarr/api/v3/movie/"):
                    mid = int(path.rsplit("/", 1)[1])
                    parent.movies.pop(mid, None)
                    self._send(200, {})
                    return
                if path.startswith("/sonarr/api/v3/series/"):
                    sid = int(path.rsplit("/", 1)[1])
                    parent.series.pop(sid, None)
                    self._send(200, {})
                    return
                if path.startswith("/sonarr/api/v3/episodefile/"):
                    fid = int(path.rsplit("/", 1)[1])
                    for sid, flist in parent.episode_files.items():
                        parent.episode_files[sid] = [f for f in flist if int(f["id"]) != fid]
                    self._send(200, {})
                    return
                self._send(404, {"message": "Not found: " + path})

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _make_app(tmp_path: Path, fake: _FakeMediaServers, with_transmission: bool = True):
    from werkzeug.security import generate_password_hash
    pw_hash = generate_password_hash("secret")
    tx_block = textwrap.dedent("""
        [transmission]
        enabled = true
        url = %s/transmission/rpc
    """ % fake.base) if with_transmission else ""
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        port = 8765
        base_url = /headroom
        [auth]
        username = antony
        password_hash = %s
        [monitor]
        quota_command = true
        [library]
        source = live
        [directories]
        path = %s
        [tautulli]
        url = %s/tautulli
        api_key = tkey
        [sonarr]
        url = %s/sonarr
        api_key = skey
        [radarr]
        url = %s/radarr
        api_key = rkey
        [plex]
        server_url = %s
        token = ptok
        [storage]
        data_dir = %s
        %s
    """ % (pw_hash, tmp_path, fake.base, fake.base, fake.base, fake.base, tmp_path / "data", tx_block)))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    client = app.test_client()
    auth = "Basic " + base64.b64encode(b"antony:secret").decode("ascii")
    return app, cfg, store, client, {"Authorization": auth}


def _csrf(client, headers):
    with client.session_transaction() as sess:
        sess["csrf"] = "test-csrf-token"
    return dict(headers, **{"X-CSRF-Token": "test-csrf-token"})


# ---------------------------------------------------------------------------
# Item 1: Sonarr v3.0.10 & v4 episodefile join, cache invalidation, guard, view rebuild
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["v3", "v4"])
def test_sonarr_episodefile_join_v3_and_v4_and_cache_invalidation(tmp_path, mode):
    fake = _FakeMediaServers(tmp_path, sonarr_mode=mode)
    try:
        ep_path = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 4" / "Ted.Lasso.S04E01.1080p.mkv", 40)
        fake.series[10] = {
            "id": 10, "title": "Ted Lasso", "year": 2020, "status": "continuing", "runtime": 45,
            "path": str(tmp_path / "TV" / "Ted Lasso"),
            "seasons": [{"seasonNumber": 4, "statistics": {"episodeFileCount": 1, "episodeCount": 1, "sizeOnDisk": 5 * GiB}}],
            "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5 * GiB},
        }
        fake.episodes[10] = [{
            "id": 101, "seriesId": 10, "seasonNumber": 4, "episodeNumber": 1,
            "hasFile": True, "episodeFileId": 501, "airDateUtc": "2026-01-01T00:00:00Z", "runtime": 45,
        }]
        fake.episode_files[10] = [{
            "id": 501, "seriesId": 10, "seasonNumber": 4, "path": ep_path, "size": 5 * GiB,
            "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
            "mediaInfo": {"videoCodec": "x264", "runTime": "0:45:00", "videoDynamicRange": ""},
        }]

        sonarr = Sonarr(fake.base + "/sonarr", "skey")
        # Seed an old unversioned empty cache entry (exactly what live v1.2.4 had!)
        fp = library._series_fingerprint(fake.series[10])
        old_cache = {
            "10": {"fingerprint": fp, "fetched_at": int(time.time()), "seasons": {}, "files": [], "file_meta": []}
        }
        refreshed = library._refresh_episode_cache(sonarr, [fake.series[10]], old_cache, full=False)
        entry = refreshed["10"]
        assert entry["version"] == library.EPISODE_CACHE_VERSION
        assert entry["files"] == [ep_path]
        assert len(entry["file_meta"]) == 1
        assert entry["file_meta"][0]["bytes"] == 5 * GiB
        assert entry["file_meta"][0]["resolution"] == 1080

        epfile_calls = [e for e in fake.events if e[0] == "GET" and e[1] == "/sonarr/api/v3/episodefile"]
        if mode == "v3":
            assert len(epfile_calls) == 1
        else:
            assert len(epfile_calls) == 0
    finally:
        fake.close()


def test_missing_sonarr_metadata_never_marks_series_untracked(tmp_path):
    ep = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 4" / "Ted.Lasso.S04E01.mkv", 40)
    payloads = {
        "radarr_movies.json": [],
        "plex_catalog.json": [],
        "plex_movies.json": [],
        "movie_copies.json": [],
        "_torrents": [],
        "sonarr_series.json": [{
            "id": 10, "title": "Ted Lasso", "year": 2020,
            "path": str(tmp_path / "TV" / "Ted Lasso"),
            "statistics": {"episodeFileCount": 10, "sizeOnDisk": 40 * GiB},
        }],
        "sonarr_files.json": [],  # Empty because metadata was missing!
        "sonarr_episodes.json": {"10": {"files": [], "file_meta": []}},
        "tv_files.json": {
            "roots": [str(tmp_path / "TV")],
            "shows": [{
                "folder": str(tmp_path / "TV" / "Ted Lasso"), "title": "Ted Lasso", "year": 2020,
                "series_id": 10, "managed": True, "in_plex": True, "section_id": "2",
                "files": [{"path": ep, "folder": str(tmp_path / "TV" / "Ted Lasso"), "bytes": 40, "season": 4, "episode": 1}],
            }],
            "files": [{"path": ep, "folder": str(tmp_path / "TV" / "Ted Lasso"), "bytes": 40, "season": 4, "episode": 1}],
            "plex_paths": [],  # Not in Plex -> should still appear in missing_plex!
        },
    }
    found = fixes.detect(payloads)
    groups = {g["key"]: g for g in found["groups"]}
    assert groups["missing_radarr"]["count"] == 0
    assert groups["missing_plex"]["count"] == 1


def test_view_fresh_invalidates_on_release_change_and_old_watch_version():
    fresh = {
        "chart": {"key": "used"},
        "category_events": [],
        "watch_version": model.WATCH_VERSION,
        "app_version": __version__,
        "entries": [],
    }
    assert library._view_fresh(fresh) is True
    assert library._view_fresh(dict(fresh, app_version="0.0.1")) is False
    assert library._view_fresh(dict(fresh, watch_version=11)) is False
    assert model.WATCH_VERSION >= 12


# ---------------------------------------------------------------------------
# Item 2: Radarr manualimport without movieId, loose-root, torrent order, error text, timestamps
# ---------------------------------------------------------------------------

def test_radarr_500_surfaces_error_preserves_torrent_and_records_timestamp(tmp_path):
    fake = _FakeMediaServers(tmp_path)
    try:
        movie_file = _touch(tmp_path / "Downloads" / "Lomu.2026" / "lomu.mkv", 50)
        fake.movies[7] = {
            "id": 7, "title": "Lomu", "year": 2026, "tmdbId": 123, "hasFile": False,
            # Destination folder intentionally does NOT exist on disk!
            "path": str(tmp_path / "Movies" / "Lomu (2026)"),
        }
        fake.torrents = [{"id": 99, "name": "Lomu.2026", "downloadDir": str(tmp_path / "Downloads"),
                          "files": [{"name": "Lomu.2026/lomu.mkv"}]}]
        fake.manual_import_fail_500.add(str(tmp_path / "Downloads" / "Lomu.2026"))

        _app, cfg, store, _client, _headers = _make_app(tmp_path, fake)
        item = {
            "id": "fix-missing_radarr-1", "group": "missing_radarr", "title": "Lomu",
            "path": movie_file, "radarr_id": 7, "section_id": "1", "media": "movie",
        }
        fixes.start_job(cfg, store, [item], fixture=False)
        for _ in range(50):
            if not fixes.job_status().get("running"):
                break
            time.sleep(0.05)

        log_rows = store.fix_log()
        assert len(log_rows) == 1
        assert log_rows[0]["status"] == "Failed"
        assert "HTTP 500" in log_rows[0]["detail"]
        assert "failed scan" in log_rows[0]["detail"]
        assert int(log_rows[0]["ts"]) > 0
        # Torrent MUST still be intact because lookup failed!
        assert len(fake.torrents) == 1
    finally:
        fake.close()


def test_radarr_import_succeeds_when_dest_folder_missing_and_avoids_scanning_shared_root(tmp_path):
    fake = _FakeMediaServers(tmp_path)
    try:
        # Case A: movie in subfolder, destination folder does NOT exist
        sub_file = _touch(tmp_path / "Movies" / "Lomu.2026.1080p" / "lomu.mkv", 50)
        fake.movies[7] = {
            "id": 7, "title": "Lomu", "year": 2026, "tmdbId": 123, "hasFile": False,
            "path": str(tmp_path / "Movies" / "Lomu (2026)"),  # does not exist!
        }
        fake.torrents = [{"id": 99, "name": "Lomu", "downloadDir": str(tmp_path / "Movies"),
                          "files": [{"name": "Lomu.2026.1080p/lomu.mkv"}]}]
        _app, cfg, store, _client, _headers = _make_app(tmp_path, fake)

        res = fixes.apply_fix(cfg, store, {
            "id": "fix-sub", "group": "missing_radarr", "title": "Lomu",
            "path": sub_file, "radarr_id": 7, "section_id": "1", "media": "movie",
        })
        assert res["status"] == "Fixed"
        # Verify manualimport was called WITHOUT movieId and BEFORE torrent removal
        mi_idx = next(i for i, e in enumerate(fake.events) if e[0] == "GET" and e[1] == "/radarr/api/v3/manualimport")
        tx_idx = next(i for i, e in enumerate(fake.events) if e[0] == "TRANSMISSION_REMOVE")
        cmd_idx = next(i for i, e in enumerate(fake.events) if e[0] == "POST" and e[1] == "/radarr/api/v3/command")
        assert "movieId" not in fake.events[mi_idx][2]
        assert mi_idx < tx_idx < cmd_idx
        assert fake.events[tx_idx][2] is False  # delete_data=False (keep file!)

        # Case B: loose file directly inside shared Movies root
        fake.events.clear()
        loose_file = _touch(tmp_path / "Movies" / "Tenzing.2026.1080p.mkv", 50)
        fake.movies[8] = {
            "id": 8, "title": "Tenzing", "year": 2026, "tmdbId": 456, "hasFile": False,
            "path": str(tmp_path / "Movies" / "Tenzing (2026)"),
        }
        res2 = fixes.apply_fix(cfg, store, {
            "id": "fix-loose", "group": "missing_radarr", "title": "Tenzing",
            "path": loose_file, "radarr_id": 8, "section_id": "1", "media": "movie",
        })
        assert res2["status"] == "Fixed"
        mi_calls = [e for e in fake.events if e[0] == "GET" and e[1] == "/radarr/api/v3/manualimport"]
        for _, _, qs in mi_calls:
            assert qs.get("folder") != fake.root_movies
            assert "movieId" not in qs
    finally:
        fake.close()


# ---------------------------------------------------------------------------
# Item 3: Full-path hash IDs prevent collisions on fixes and TV duplicates
# ---------------------------------------------------------------------------

def test_full_path_hash_ids_prevent_fix_and_tvcopy_collisions(tmp_path):
    tail = "Season 01/Common.Show.Name.S01E01.1080p.WEB-DL.mkv"
    assert len(tail) > 40
    p1 = _touch(tmp_path / "TV" / "ShowA" / tail, 40)
    p2 = _touch(tmp_path / "TV" / "ShowB" / tail, 40)
    p1_dup = _touch(tmp_path / "TV" / "ShowA" / "Season 01" / ("Copy." + tail.split("/", 1)[1]), 30)
    p2_dup = _touch(tmp_path / "TV" / "ShowB" / "Season 01" / ("Copy." + tail.split("/", 1)[1]), 30)

    payloads = {
        "radarr_movies.json": [], "plex_catalog.json": [], "plex_movies.json": [],
        "movie_copies.json": [], "_torrents": [], "sonarr_series.json": [], "sonarr_files.json": [],
        "tv_files.json": {
            "roots": [str(tmp_path / "TV")],
            "shows": [
                {"folder": str(tmp_path / "TV" / "ShowA"), "title": "ShowA", "year": 2020,
                 "series_id": None, "managed": True, "in_plex": False, "section_id": "2",
                 "files": [{"path": p1, "folder": str(tmp_path / "TV" / "ShowA"), "bytes": 40, "season": 1, "episode": 1},
                           {"path": p1_dup, "folder": str(tmp_path / "TV" / "ShowA"), "bytes": 30, "season": 1, "episode": 1}]},
                {"folder": str(tmp_path / "TV" / "ShowB"), "title": "ShowB", "year": 2020,
                 "series_id": None, "managed": True, "in_plex": False, "section_id": "2",
                 "files": [{"path": p2, "folder": str(tmp_path / "TV" / "ShowB"), "bytes": 40, "season": 1, "episode": 1},
                           {"path": p2_dup, "folder": str(tmp_path / "TV" / "ShowB"), "bytes": 30, "season": 1, "episode": 1}]},
            ],
            "files": [
                {"path": p1, "folder": str(tmp_path / "TV" / "ShowA"), "bytes": 40, "season": 1, "episode": 1},
                {"path": p2, "folder": str(tmp_path / "TV" / "ShowB"), "bytes": 40, "season": 1, "episode": 1},
            ],
            "plex_paths": [],
        },
    }
    found = fixes.detect(payloads)
    ids = [row["id"] for g in found["groups"] for row in g["items"]]
    assert len(ids) == 2
    assert len(set(ids)) == 2

    dups = tvfiles._duplicates(payloads["tv_files.json"]["shows"])
    dup_ids = [row["id"] for row in dups]
    assert len(dup_ids) == 2
    assert len(set(dup_ids)) == 2
    assert all(i.startswith("tvcopy-") and len(i) == len("tvcopy-") + 16 for i in dup_ids)


# ---------------------------------------------------------------------------
# Item 6: Complete End-to-End Action Audit across ALL flows (plan + execute)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sonarr_mode", ["v3", "v4"])
def test_end_to_end_action_audit(tmp_path, sonarr_mode, caplog, monkeypatch):
    monkeypatch.setattr(fixes, "IMPORT_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(fixes, "IMPORT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(fixes, "PLEX_SCAN_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(removal, "_sync_after_delete", lambda cfg, store: None)
    monkeypatch.setattr(library, "start_warm", lambda *a, **kw: None)
    monkeypatch.setattr(library, "mark_dirty", lambda *a, **kw: None)
    monkeypatch.setattr(library, "sync", lambda *a, **kw: {})
    fake = _FakeMediaServers(tmp_path, sonarr_mode=sonarr_mode)
    try:
        # Prepare real files on disk for every single flow
        movie_del = _touch(tmp_path / "Movies" / "Old Film (2019)" / "old.mkv", 100)
        whole_show_ep = _touch(tmp_path / "TV" / "Whole Show" / "Season 1" / "Whole.Show.S01E01.mkv", 100)
        movie_dup_kept = _touch(tmp_path / "Movies" / "Wilderpeople (2016)" / "wilderpeople.1080p.mkv", 200)
        movie_dup_extra = _touch(tmp_path / "Movies" / "Wilderpeople (2016)" / "wilderpeople.720p.mkv", 120)
        tv_dup_kept = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 1" / "Ted.Lasso.S01E01.1080p.mkv", 200)
        tv_dup_extra = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 1" / "Ted.Lasso.S01E01.720p.mkv", 120)
        inc_movie = _touch(tmp_path / "Movies" / "Half.Film.mkv.part", 90)
        inc_tv = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 1" / "ep.cyberducksegment", 80)
        swap_movie_path = _touch(tmp_path / "Movies" / "The Odyssey (2026)" / "odyssey.1080p.mkv", 60)
        swap_tv_path = _touch(tmp_path / "TV" / "Ted Lasso" / "Season 4" / "Ted.Lasso.S04E01.1080p.mkv", 60)

        # Library fixes files (all 3 tabs x movie + TV)
        fix_m_plex = _touch(tmp_path / "Movies" / "Missing Plex (2022)" / "mp.mkv", 50)
        fix_m_untracked = _touch(tmp_path / "Movies" / "Lomu.2026.1080p" / "lomu.mkv", 50)
        fix_m_not_managed = _touch(tmp_path / "Movies" / "Harbor Lights (2021)" / "harbor.mkv", 50)
        fix_t_plex = _touch(tmp_path / "TV" / "South Park" / "Season 1" / "South.Park.S01E01.mkv", 50)
        fix_t_untracked = _touch(tmp_path / "TV" / "South Park" / "Season 1" / "South.Park.S01E02.mkv", 50)
        fix_t_not_managed_dir = tmp_path / "TV" / "Solar System"
        _touch(fix_t_not_managed_dir / "Season 1" / "Solar.System.S01E01.mkv", 50)

        # Seed Radarr & Sonarr fake servers
        fake.movies = {
            1: {"id": 1, "title": "Old Film", "year": 2019, "tmdbId": 1001, "hasFile": True,
                "path": str(tmp_path / "Movies" / "Old Film (2019)"), "movieFile": {"path": movie_del, "size": 8 * GiB}},
            2: {"id": 2, "title": "The Odyssey", "year": 2026, "tmdbId": 1002, "hasFile": True,
                "path": str(tmp_path / "Movies" / "The Odyssey (2026)"), "movieFile": {"path": swap_movie_path, "size": 24 * GiB}},
            3: {"id": 3, "title": "Lomu", "year": 2026, "tmdbId": 1003, "hasFile": False,
                "path": str(tmp_path / "Movies" / "Lomu (2026)")},  # dest folder does NOT exist!
        }
        fake.series = {
            10: {"id": 10, "title": "Ted Lasso", "year": 2020, "status": "continuing", "runtime": 45,
                 "path": str(tmp_path / "TV" / "Ted Lasso"),
                 "seasons": [
                     {"seasonNumber": 1, "monitored": True},
                     {"seasonNumber": 2, "monitored": True},
                     {"seasonNumber": 4, "monitored": True},
                 ]},
            11: {"id": 11, "title": "Whole Show", "year": 2018, "status": "ended", "runtime": 45,
                 "path": str(tmp_path / "TV" / "Whole Show"),
                 "seasons": [{"seasonNumber": 1, "monitored": True}]},
            12: {"id": 12, "title": "South Park", "year": 1997, "status": "continuing", "runtime": 22,
                 "path": str(tmp_path / "TV" / "South Park"),
                 "seasons": [{"seasonNumber": 1, "monitored": True}]},
        }
        fake.episodes = {
            10: [
                {"id": 1001, "seriesId": 10, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 2001, "runtime": 45},
                {"id": 1004, "seriesId": 10, "seasonNumber": 4, "episodeNumber": 1, "hasFile": True, "episodeFileId": 2004, "runtime": 45},
            ],
            11: [
                {"id": 1101, "seriesId": 11, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 2101, "runtime": 45},
            ],
        }
        fake.episode_files = {
            10: [
                {"id": 2001, "seriesId": 10, "seasonNumber": 1, "path": tv_dup_kept, "size": 4 * GiB,
                 "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                 "mediaInfo": {"videoCodec": "x264", "runTime": "0:45:00"}},
                {"id": 2004, "seriesId": 10, "seasonNumber": 4, "path": swap_tv_path, "size": 10 * GiB,
                 "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                 "mediaInfo": {"videoCodec": "x264", "runTime": "0:45:00"}},
            ],
            11: [
                {"id": 2101, "seriesId": 11, "seasonNumber": 1, "path": whole_show_ep, "size": 3 * GiB},
            ],
        }
        # Smaller releases for Oversized swap (movie + TV episode)
        fake.radarr_releases[2] = [{
            "guid": "radarr-smaller-1", "indexerId": 1, "title": "The.Odyssey.2026.1080p.WEB-DL.x265",
            "size": 5 * GiB, "seeders": 40, "indexer": "NZB",
            "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
            "rejected": False, "rejections": [],
        }]
        fake.sonarr_releases[("ep", 1004)] = [{
            "guid": "sonarr-smaller-ep4", "indexerId": 2, "title": "Ted.Lasso.S04E01.1080p.WEB-DL.x265",
            "size": 1 * GiB, "seeders": 30, "indexer": "NZB",
            "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
            "rejected": False, "rejections": [],
        }]

        _app, cfg, store, client, auth = _make_app(tmp_path, fake)

        # Build fix rows via fixes.detect (exact production IDs)
        fix_payloads = {
            "radarr_movies.json": [
                {"id": 3, "title": "Lomu", "year": 2026, "tmdbId": 1003, "hasFile": False, "radarrHasFile": False,
                 "path": str(tmp_path / "Movies" / "Lomu (2026)"), "movieFile": {}},
            ],
            "plex_catalog.json": [
                {"rating_key": "21", "title": "Missing Plex", "year": 2022, "files": [fix_m_plex],
                 "size": 50, "guids": ["tmdb://2001"], "section_id": "1", "plex_deleted": True},
                {"rating_key": "22", "title": "Lomu", "year": 2026, "files": [fix_m_untracked],
                 "size": 50, "guids": ["tmdb://1003"], "section_id": "1", "plex_deleted": False},
                {"rating_key": "23", "title": "Harbor Lights", "year": 2021, "files": [fix_m_not_managed],
                 "size": 50, "guids": ["tmdb://2003"], "section_id": "1", "plex_deleted": False},
            ],
            "plex_movies.json": [],
            "movie_copies.json": [],
            "_torrents": [],
            "sonarr_series.json": [fake.series[12]],
            "sonarr_files.json": [{"series_id": 12, "path": fix_t_plex}],
            "sonarr_episodes.json": {"12": {"version": library.EPISODE_CACHE_VERSION, "files": [fix_t_plex], "file_meta": []}},
            "tv_files.json": {
                "roots": [str(tmp_path / "TV")],
                "shows": [
                    {"folder": str(tmp_path / "TV" / "South Park"), "title": "South Park", "year": 1997,
                     "series_id": 12, "managed": True, "in_plex": True, "section_id": "2",
                     "files": [
                         {"path": fix_t_plex, "folder": str(tmp_path / "TV" / "South Park"), "bytes": 50, "season": 1, "episode": 1},
                         {"path": fix_t_untracked, "folder": str(tmp_path / "TV" / "South Park"), "bytes": 50, "season": 1, "episode": 2},
                     ]},
                    {"folder": str(fix_t_not_managed_dir), "title": "Solar System", "year": 2024,
                     "series_id": None, "managed": False, "in_plex": False, "section_id": "2", "tvdb": "77777",
                     "files": [{"path": str(fix_t_not_managed_dir / "Season 1" / "Solar.System.S01E01.mkv"),
                                "folder": str(fix_t_not_managed_dir), "bytes": 50, "season": 1, "episode": 1}]},
                ],
                "files": [
                    {"path": fix_t_plex, "folder": str(tmp_path / "TV" / "South Park"), "bytes": 50, "season": 1, "episode": 1},
                    {"path": fix_t_untracked, "folder": str(tmp_path / "TV" / "South Park"), "bytes": 50, "season": 1, "episode": 2},
                ],
                "plex_paths": [fix_t_untracked],
            },
        }
        detected_fixes = fixes.detect(fix_payloads)

        movie_dup_id = "copy-" + hashlib.sha1(movie_dup_extra.encode("utf-8")).hexdigest()[:16]
        tv_dup_id = "tvcopy-" + hashlib.sha1(tv_dup_extra.encode("utf-8")).hexdigest()[:16]

        # Build a live saved view (NO source payloads!) — exact live production state
        saved_view = {
            "watch_version": model.WATCH_VERSION,
            "app_version": __version__,
            "summary": {"used": 50 * GiB, "total": 100 * GiB, "free": 50 * GiB, "junk_bytes": 0,
                        "reclaimable": 15 * GiB, "count": 4, "movie_bytes": 32 * GiB, "tv_bytes": 17 * GiB,
                        "music_bytes": 0, "other_bytes": 1 * GiB, "history": {}},
            "quota_raw": {"used": 50 * GiB, "total": 100 * GiB, "other_bytes": 1 * GiB, "junk_bytes": 0, "history": {}},
            "quota": {"used": 50 * GiB, "total": 100 * GiB, "free": 50 * GiB, "pct": 50},
            "users": [],
            "categories": [],
            "top": [],
            "chart": {"key": "used", "name": "Used", "bytes": 50 * GiB, "total": 100 * GiB, "children": []},
            "category_events": [],
            "entries": [
                {"id": "movie-1", "kind": "movie", "title": "Old Film", "year": 2019,
                 "bytes": 8 * GiB, "score": 300, "kept": False, "manager": "Radarr",
                 "path": str(tmp_path / "Movies" / "Old Film (2019)"), "files": [movie_del], "watchers": []},
                {"id": "movie-2", "kind": "movie", "title": "The Odyssey", "year": 2026,
                 "bytes": 24 * GiB, "score": 120, "kept": False, "manager": "Radarr",
                 "resolution": "1080p", "codec": "x264", "hdr": False, "runtime_min": 120,
                 "path": str(tmp_path / "Movies" / "The Odyssey (2026)"), "files": [swap_movie_path], "watchers": []},
                {"id": "show-10", "kind": "show", "title": "Ted Lasso", "year": 2020,
                 "bytes": 14 * GiB, "score": 200, "kept": False, "manager": "Sonarr",
                 "path": str(tmp_path / "TV" / "Ted Lasso"), "watchers": [],
                 "seasons": [
                     {"id": "season-10-1", "number": 1, "bytes": 4 * GiB, "default": True, "role": "past", "score": 200},
                     {"id": "season-10-4", "number": 4, "bytes": 10 * GiB, "default": False, "role": "current", "score": 80},
                 ]},
                {"id": "show-11", "kind": "show", "title": "Whole Show", "year": 2018,
                 "bytes": 3 * GiB, "score": 260, "kept": False, "manager": "Sonarr",
                 "path": str(tmp_path / "TV" / "Whole Show"), "watchers": [],
                 "seasons": [
                     {"id": "season-11-1", "number": 1, "bytes": 3 * GiB, "default": True, "role": "past", "score": 260},
                 ]},
            ],
            "oversized": [
                {"id": "movie-2", "kind": "movie", "title": "The Odyssey", "year": 2026,
                 "bytes": 24 * GiB, "expected_bytes": 5 * GiB, "saving_bytes": 19 * GiB,
                 "resolution": "1080p", "codec": "x264", "hdr": False, "kept": False,
                 "basis": {"expected_bytes": 5 * GiB, "hdr": False}},
                {"id": "season-10-4", "kind": "season", "title": "Ted Lasso · Season 4", "year": 2020,
                 "bytes": 10 * GiB, "expected_bytes": 1 * GiB, "saving_bytes": 9 * GiB,
                 "resolution": "1080p", "codec": "x264", "hdr": False, "kept": False,
                 "basis": {"expected_bytes": 1 * GiB, "hdr": False, "partial_season": True,
                           "flagged_paths": [swap_tv_path]}},
            ],
            "look": {
                "duplicates": {"items": [
                    {"id": movie_dup_id, "title": "Wilderpeople", "path": movie_dup_extra,
                     "files": [movie_dup_extra], "bytes": 120, "media": "movie",
                     "kept_path": movie_dup_kept, "kept_label": os.path.basename(movie_dup_kept)},
                    {"id": tv_dup_id, "title": "Ted Lasso · S01E01", "path": tv_dup_extra,
                     "files": [tv_dup_extra], "bytes": 120, "media": "tv",
                     "kept_path": tv_dup_kept, "kept_label": os.path.basename(tv_dup_kept)},
                ]},
                "incomplete": {"items": [
                    {"id": "inc-movie", "name": "Half.Film.mkv.part", "path": inc_movie, "bytes": 90},
                    {"id": "inc-tv", "name": "ep.cyberducksegment", "path": inc_tv, "bytes": 80},
                ]},
                "music": {"count": 0, "bytes": 0},
            },
            "library_fixes": detected_fixes,
        }
        store.save_library_state(
            payloads={
                "space.json": {"roots": {"movies": [str(tmp_path / "Movies")], "tv": [str(tmp_path / "TV")]}},
                "radarr_movies.json": list(fake.movies.values()),
                "sonarr_series.json": list(fake.series.values()),
            },
            movies=list(fake.movies.values()),
            series=list(fake.series.values()),
            view=saved_view,
            synced_at=int(time.time()),
        )
        store.save_scan(str(tmp_path), 1000, [], 0.1, report={"scan_root": str(tmp_path), "videos": [], "incomplete": [
            {"path": inc_movie, "bytes": 90}, {"path": inc_tv, "bytes": 80},
        ]})
        library.publish_view(store, saved_view)

        headers = _csrf(client, auth)

        # 1. Keep & Unkeep
        r = client.post("/headroom/api/keep", headers=headers, json={"id": "movie-1", "kept": True})
        assert r.status_code == 200 and "movie-1" in r.get_json()["kept"]
        # Kept item is rejected by plan AND rejection is logged
        r = client.post("/headroom/api/remove/plan", headers=headers, json={"items": [{"id": "movie-1"}]})
        assert r.status_code == 400
        assert any(rec.name == "headroom.preview" and "(400)" in rec.message for rec in caplog.records)
        # Unkeep restores ability to plan
        r = client.post("/headroom/api/unkeep", headers=headers, json={"ids": ["movie-1"]})
        assert r.status_code == 200 and "movie-1" not in r.get_json()["kept"]

        # 2. Reclaim delete: movie, season, whole show
        for label, sel in [
            ("movie", [{"id": "movie-1"}]),
            ("season", [{"id": "show-10", "seasons": ["season-10-1"]}]),
            ("show", [{"id": "show-11", "seasons": ["season-11-1"]}]),
        ]:
            p = client.post("/headroom/api/remove/plan", headers=headers, json={"items": sel})
            assert p.status_code == 200, (label, p.get_json())
            ex = client.post("/headroom/api/remove", headers=headers, json={"items": sel})
            assert ex.status_code == 200 and ex.get_json()["ok"] is True, (label, ex.get_json())

        # 3. Duplicates: movie + TV (from saved view, payloads=None!)
        for dup_id, extra_path, kept_path in [
            (movie_dup_id, movie_dup_extra, movie_dup_kept),
            (tv_dup_id, tv_dup_extra, tv_dup_kept),
        ]:
            p = client.post("/headroom/api/remove/plan", headers=headers, json={"items": [{"id": dup_id}]})
            assert p.status_code == 200, (dup_id, p.get_json())
            ex = client.post("/headroom/api/remove", headers=headers, json={"items": [{"id": dup_id}]})
            assert ex.status_code == 200 and ex.get_json()["ok"] is True, (dup_id, ex.get_json())
            assert not os.path.exists(extra_path)
            assert os.path.isfile(kept_path)

        # 4. Incomplete: movie .part + TV .cyberducksegment
        inc_paths = ["inc-movie", "inc-tv"]
        p = client.post("/headroom/api/look/incomplete/plan", headers=headers, json={"ids": inc_paths})
        assert p.status_code == 200, p.get_json()
        ex = client.post("/headroom/api/look/incomplete", headers=headers, json={"ids": inc_paths})
        assert ex.status_code == 200 and ex.get_json()["ok"] is True, ex.get_json()
        assert not os.path.exists(inc_movie) and not os.path.exists(inc_tv)

        # 5. Oversized swap: movie + TV (tests Sonarr v3 episodefile join & v4 embed!)
        for item_id in ("movie-2", "season-10-4"):
            s = client.get("/headroom/api/replace/search?id=%s&swap=1" % item_id, headers=headers)
            assert s.status_code == 200, (item_id, s.get_json())
            payload = s.get_json()
            cands = payload.get("releases") or payload.get("candidates") or payload.get("items") or []
            assert len(cands) >= 1, (item_id, payload)
            pick = cands[0]
            g = client.post("/headroom/api/replace/grab", headers=headers, json={
                "id": item_id, "guid": pick["guid"], "indexer_id": pick["indexer_id"],
                "episodes": pick.get("episodes"),
            })
            assert g.status_code == 200 and g.get_json()["ok"] is True, (item_id, g.get_json())

        # 6. Library fixes: all 3 tabs x movie + TV (6 flows)
        all_fix_rows = [row for g in detected_fixes["groups"] for row in g["items"]]
        assert len(all_fix_rows) == 6
        for row in all_fix_rows:
            p = client.post("/headroom/api/fixes/plan", headers=headers, json={"ids": [row["id"]], "group": row["group"]})
            assert p.status_code == 200, (row["title"], p.get_json())
            assert p.get_json()["count"] == 1
            r = client.post("/headroom/api/fixes/run", headers=headers, json={"ids": [row["id"]], "group": row["group"]})
            assert r.status_code == 200, (row["title"], r.get_json())
            for _ in range(50):
                st = client.get("/headroom/api/fixes/status", headers=headers).get_json()
                if not st["job"].get("running"):
                    break
                time.sleep(0.05)
            last = st["job"]["results"][-1]
            assert last["status"] in ("Fixed", "Needs attention"), (row["title"], last)
            assert int(last["ts"]) > 0
    finally:
        fake.close()
