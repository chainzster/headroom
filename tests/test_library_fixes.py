import os
import textwrap
from pathlib import Path

from headroom import fixes
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.storage import Store


def _touch(path: Path, size: int = 20) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return str(path)


def test_detects_the_three_library_fix_groups(tmp_path):
    deleted = _touch(tmp_path / "Movies" / "The.Odyssey.2026.mkv", 40)
    missing = _touch(tmp_path / "Movies" / "Me Before You (2016)" / "me.mkv", 30)
    plex_only = _touch(tmp_path / "Movies" / "Harbor Lights (2021)" / "harbor.mkv", 25)
    loose = _touch(tmp_path / "Movies" / "Project.Hail.Mary.2026.mkv", 22)
    payloads = {
        "radarr_movies.json": [{
            "id": 7, "title": "Me Before You", "year": 2016, "tmdbId": 296098,
            "hasFile": False, "radarrHasFile": False,
            "path": str(tmp_path / "Movies" / "Me Before You (2016)"),
            "movieFile": {},
        }],
        "plex_catalog.json": [
            {"rating_key": "11", "title": "The Odyssey", "year": 2026, "files": [deleted],
             "size": 40, "guids": ["tmdb://1"], "section_id": "1", "plex_deleted": True},
            {"rating_key": "12", "title": "Me Before You", "year": 2016, "files": [missing],
             "size": 30, "guids": ["tmdb://296098"], "section_id": "1", "plex_deleted": False},
            {"rating_key": "13", "title": "Harbor Lights", "year": 2021, "files": [plex_only],
             "size": 25, "guids": ["tmdb://99"], "section_id": "1", "plex_deleted": False},
        ],
        "plex_movies.json": [{
            "id": "disk-1", "title": "Project Hail Mary", "year": 2026, "bytes": 22,
            "files": [loose], "disk_only": True,
        }],
        "movie_copies.json": [],
        "_torrents": [],
    }
    found = fixes.detect(payloads)
    groups = {group["key"]: group for group in found["groups"]}
    assert groups["missing_plex"]["count"] == 2
    assert groups["missing_radarr"]["count"] == 1
    assert groups["not_in_radarr"]["count"] == 1
    assert groups["missing_radarr"]["items"][0]["title"] == "Me Before You"
    assert "Import into Radarr" in groups["missing_radarr"]["items"][0]["action"]
    assert groups["not_in_radarr"]["items"][0]["tmdb_id"] == "99"


def test_title_only_match_is_left_out_of_select_all(tmp_path):
    path = _touch(tmp_path / "Movies" / "The Return.mkv", 18)
    payloads = {
        "radarr_movies.json": [{
            "id": 3, "title": "The Return", "year": 0, "hasFile": False, "radarrHasFile": False,
            "path": str(tmp_path / "Movies" / "Other"), "movieFile": {},
        }],
        "plex_catalog.json": [{
            "rating_key": "44", "title": "The Return", "year": 0, "files": [path],
            "size": 18, "guids": [], "section_id": "1", "plex_deleted": False,
        }],
        "plex_movies.json": [],
        "movie_copies.json": [],
        "_torrents": [],
    }
    found = fixes.detect(payloads)
    row = found["groups"][1]["items"][0]
    assert row["ambiguous"] is True
    assert row["selectable"] is False
    assert "title only" in row["warning"]
    assert found["count"] == 1
    assert found["fixable"] == 0


def test_plex_refresh_includes_the_folder(monkeypatch):
    seen = {}

    def fake(service, url, headers=None, timeout=20, secrets=()):
        seen["url"] = url
        seen["token"] = headers.get("X-Plex-Token")
        return b"", "text/plain"

    monkeypatch.setattr("headroom.plex.request_bytes", fake)
    from headroom import plex
    plex.refresh_section("http://plex.local:32400", "tok", "2", "/data/Movies")
    assert seen["url"] == "http://plex.local:32400/library/sections/2/refresh?path=%2Fdata%2FMovies"
    assert seen["token"] == "tok"


def test_radarr_import_removes_the_torrent_and_keeps_the_file(tmp_path, monkeypatch):
    movie = tmp_path / "Movies" / "Me Before You (2016)" / "me.mkv"
    path = _touch(movie, 16)
    calls = []

    class FakeRadarr:
        def __init__(self, url, key):
            pass

        def manual_import(self, folder, movie_id=None):
            calls.append(("lookup", folder, movie_id))
            return [{"path": path, "quality": {"quality": {"name": "Bluray"}}, "languages": [],
                     "rejections": []}]

        def manual_import_files(self, files):
            calls.append(("import", files[0]["path"], files[0]["movieId"]))
            assert os.path.isfile(path)

        def movie(self, movie_id):
            return {"hasFile": True, "path": str(movie.parent),
                    "movieFile": {"path": path}}

    monkeypatch.setattr(fixes, "Radarr", FakeRadarr)
    monkeypatch.setattr(fixes, "_drop_torrent_keep_file", lambda cfg, file_path: calls.append(("torrent", file_path)))
    monkeypatch.setattr(fixes, "_scan_plex", lambda cfg, section, folder: calls.append(("scan", folder)))

    class Cfg:
        radarr_url = "http://radarr"
        radarr_api_key = "k"

    result = fixes.apply_fix(Cfg(), None, {
        "id": "fix-1", "group": "missing_radarr", "title": "Me Before You",
        "path": path, "radarr_id": 7, "section_id": "1",
    })
    assert result["status"] == "Fixed"
    assert calls[0] == ("lookup", str(movie.parent), None)
    assert calls[1][0] == "torrent"
    assert calls[2][0] == "import"
    assert os.path.isfile(path)


def test_adding_a_movie_never_searches(monkeypatch):
    posted = {}

    class FakeRadarr:
        def __init__(self, url, key):
            pass

        def movies(self):
            return [{"qualityProfileId": 4, "path": "/data/Movies/Other (2020)", "rootFolderPath": "/data/Movies"}]

        def lookup_tmdb(self, tmdb_id):
            return {"title": "Harbor Lights", "tmdbId": int(tmdb_id), "year": 2021}

        def quality_profiles(self):
            return [{"id": 4, "name": "HD"}]

        def root_folders(self):
            return [{"path": "/data/Movies"}]

        def add_movie(self, body):
            posted.update(body)
            return {"id": 88}

    monkeypatch.setattr(fixes, "Radarr", FakeRadarr)

    class Cfg:
        radarr_url = "http://radarr"
        radarr_api_key = "k"
        radarr_quality_profile = ""
        radarr_root_folder = ""

    movie_id = fixes._add_movie(Cfg(), {"tmdb_id": "99"})
    assert movie_id == 88
    assert posted["addOptions"]["searchForMovie"] is False
    assert posted["monitored"] is True
    assert posted["rootFolderPath"] == "/data/Movies"


def test_disk_only_scan_uses_the_movie_section(tmp_path):
    loose = _touch(tmp_path / "Movies" / "Project.Hail.Mary.2026.mkv", 22)
    payloads = {
        "radarr_movies.json": [],
        "plex_catalog.json": [{
            "rating_key": "11", "title": "Other", "year": 2020,
            "files": [str(tmp_path / "missing.mkv")],
            "size": 10, "guids": [], "section_id": "4", "plex_deleted": True,
        }],
        "plex_movies.json": [{
            "id": "disk-1", "title": "Project Hail Mary", "year": 2026, "bytes": 22,
            "files": [loose], "disk_only": True, "section_id": "",
        }],
        "movie_copies.json": [],
        "_torrents": [],
    }
    found = fixes.detect(payloads)
    row = found["groups"][0]["items"][0]
    assert row["title"] == "Project Hail Mary"
    assert row["section_id"] == "4"


def test_live_fixes_do_not_use_sample_rows(tmp_path, monkeypatch):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        port = 8765
        base_url = /headroom
        [monitor]
        quota_command = true
        [library]
        source = live
        [tautulli]
        url = http://tautulli.example
        api_key = t
        [sonarr]
        url = http://sonarr.example
        api_key = s
        [radarr]
        url = http://radarr.example
        api_key = r
        [storage]
        data_dir = %s
    """ % (tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    client = app.test_client()
    redirected = client.get("/headroom/reclaim/fixes")
    assert redirected.status_code == 302
    assert redirected.headers["Location"].endswith("/fixes")
    page = client.get("/headroom/fixes").data.decode("utf-8")
    assert "The Odyssey" not in page
    assert "Sample data" not in page


def test_fixture_fixes_page_lists_all_three_groups(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        port = 8765
        base_url = /headroom
        [monitor]
        quota_command = true
        [library]
        source = fixture
        [storage]
        data_dir = %s
    """ % (tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    client = app.test_client()
    redirected = client.get("/headroom/reclaim/fixes")
    assert redirected.status_code == 302
    assert redirected.headers["Location"].endswith("/fixes")
    page = client.get("/headroom/fixes").data.decode("utf-8")
    assert "Missing in Plex" in page
    assert "Not imported" in page
    assert "Not in Radarr/Sonarr" in page
    assert 'class="nav-count">4</span>' in page
    assert 'class="nav-count">3</span>' in page
    assert "Missing in Plex 3" not in page
    assert ">History</h2>" not in page
    assert "The Odyssey" in page
    assert "Library fixes" in page
    assert "cannot be undone" in page
    assert 'class="fix-action-pill"' in page
    assert '<button type="button" class="tip-btn fix-warn-btn"' not in page
    overview = client.get("/headroom/").data.decode("utf-8")
    assert "Library fixes" in overview
    assert "missing in Plex" in overview
    more = client.get("/headroom/more")
    assert more.status_code == 302
    assert more.headers["Location"].endswith("/headroom/settings")
    settings_page = client.get("/headroom/settings").data.decode("utf-8")
    assert ">Settings</h1>" in settings_page
    assert "Files" in settings_page
    assert 'data-theme-choice="system"' in settings_page
    old = client.get("/headroom/look/duplicates")
    assert old.status_code == 302
    assert old.headers["Location"].endswith("/reclaim/duplicates")
    followed = client.get("/headroom/look/duplicates", follow_redirects=True)
    assert followed.status_code == 200
    assert "Duplicates" in followed.data.decode("utf-8")
    never = client.get("/headroom/reclaim?view=never")
    assert never.status_code == 302
    assert never.headers["Location"].endswith("/reclaim/never")
    never_page = client.get("/headroom/reclaim/never")
    assert never_page.status_code == 200
    assert 'name="never"' in never_page.data.decode("utf-8")
    ranked = client.get("/headroom/reclaim").data.decode("utf-8")
    assert "Library fixes" in ranked
    assert 'class="nav-count"' in ranked
    assert '<span class="nav-count">9</span>' in ranked
    assert 'value="season"' not in ranked
    assert 'class="toggle"' not in ranked
    assert 'name="never" hidden' in ranked
    assert 'name="never" hidden checked' not in ranked
    assert ranked.index("<h1>Reclaim</h1>") < ranked.index('class="reclaim-tabs"')
    seasons = client.get("/headroom/reclaim/seasons")
    assert seasons.status_code == 302
    assert "type=show" in seasons.headers["Location"]
    ranked_tv = client.get("/headroom/reclaim?type=show").data.decode("utf-8")
    assert ">Reclaim</h1>" in ranked_tv
    assert ">Seasons</h1>" not in ranked_tv
