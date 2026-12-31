"""Tests for Library Fixes resolution improvements and universal/bulk Ignore."""

from __future__ import annotations

import json
import stat
import textwrap
from unittest.mock import patch

from headroom import fixes, plex, transmission
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.storage import Store

FAKE_QUOTA = """#!/bin/sh
cat <<'OUT'
Disk quotas for user test (uid 1000):
     Filesystem   space   quota   limit   grace   files   quota   limit   grace
      /dev/sda1    850G   1000G   1000G            10       0       0
OUT
"""


def _make_cfg(tmp_path):
    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        base_url = /headroom
        [monitor]
        quota_command = {script}
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / "data"}
        [radarr]
        url = http://radarr.local
        api_key = rkey
        [sonarr]
        url = http://sonarr.local
        api_key = skey
        [plex]
        url = http://plex.local
        token = ptoken
    """))
    return load_config(str(conf))


def test_import_existing_ignores_lookup_rejections_and_infers_quality(tmp_path):
    cfg = _make_cfg(tmp_path)
    movie_file = tmp_path / "Movies" / "Cosmic.Dawn.2025.1080p.WEB-DL.h264.AAC.mkv"
    movie_file.parent.mkdir(parents=True)
    movie_file.write_bytes(b"0" * 1024)

    captured = {}
    scanned = []

    class FakeRadarr:
        def __init__(self, *args, **kwargs):
            pass

        def root_folders(self):
            return [{"path": str(tmp_path / "Movies")}]

        def manual_import(self, path, movie_id=None):
            return [{
                "path": str(movie_file),
                "quality": {"quality": {"id": 0, "name": "Unknown"}, "revision": {"version": 1, "real": 0}},
                "languages": [],
                "rejections": [{"reason": "Unknown Movie", "type": "permanent"}],
            }]

        def manual_import_files(self, files):
            captured["files"] = files

        def movie(self, movie_id):
            return {
                "id": movie_id,
                "hasFile": True,
                "path": str(tmp_path / "Movies" / "Cosmic Dawn (2025)"),
                "movieFile": {"path": str(tmp_path / "Movies" / "Cosmic Dawn (2025)" / movie_file.name)},
            }

    item = {
        "id": "fix-1",
        "group": "missing_radarr",
        "title": "Cosmic Dawn",
        "path": str(movie_file),
        "radarr_id": 1003,
        "section_id": "4",
        "movie_section_id": "1",
    }
    with patch.object(fixes, "Radarr", FakeRadarr), \
         patch.object(fixes, "_drop_torrent_keep_file"), \
         patch.object(fixes, "_scan_plex", side_effect=lambda _c, sec, folder: scanned.append((str(sec), folder))):
        res = fixes._import_existing(cfg, item, str(movie_file), 1003)

    assert res["status"] == "Fixed"
    sent = captured["files"][0]
    assert sent["movieId"] == 1003
    assert sent["quality"]["quality"]["id"] == 3  # WEBDL-1080p
    assert sent["languages"] == [{"id": 1, "name": "English"}]
    assert ("4", str(movie_file.parent)) in scanned
    assert ("1", str(tmp_path / "Movies" / "Cosmic Dawn (2025)")) in scanned


def test_import_existing_still_blocks_real_rejections(tmp_path):
    cfg = _make_cfg(tmp_path)
    movie_file = tmp_path / "Movies" / "Sample.mkv"
    movie_file.parent.mkdir(parents=True)
    movie_file.write_bytes(b"0" * 512)

    class FakeRadarr:
        def __init__(self, *args, **kwargs):
            pass

        def root_folders(self):
            return [{"path": str(tmp_path / "Movies")}]

        def manual_import(self, path, movie_id=None):
            return [{
                "path": str(movie_file),
                "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
                "languages": [{"id": 1, "name": "English"}],
                "rejections": [{"reason": "Sample file", "type": "permanent"}],
            }]

    item = {"id": "fix-2", "group": "missing_radarr", "title": "Sample", "path": str(movie_file), "radarr_id": 5}
    with patch.object(fixes, "Radarr", FakeRadarr):
        res = fixes._import_existing(cfg, item, str(movie_file), 5)
    assert res["status"] == "Needs attention"
    assert res["detail"] == "Sample file"


def test_sonarr_episode_matching_and_duplicate_guard(tmp_path):
    cyber_eps = [
        {"id": 100, "seasonNumber": 0, "episodeNumber": 1, "title": "Inside Cyber City", "hasFile": False},
        {"id": 101, "seasonNumber": 1, "episodeNumber": 1, "title": "Data 1: Memories of the Past", "hasFile": False},
        {"id": 102, "seasonNumber": 1, "episodeNumber": 2, "title": "Data 2: The Decoy Program", "hasFile": False},
        {"id": 103, "seasonNumber": 1, "episodeNumber": 3, "title": "Data 3: Crimson Media", "hasFile": False},
    ]
    assert [e["id"] for e in fixes._match_sonarr_episodes(
        "/tv/Cyber/Cyber.City.Oedo.808.E01.Memories.of.the.Past.1990.1080p.BluRay.AAC.x264.mkv", cyber_eps
    )] == [101]
    assert [e["id"] for e in fixes._match_sonarr_episodes(
        "/tv/Cyber/Cyber.City.Oedo.808.E03.Crimson.Media.1990.1080p.BluRay.AAC.x264.mkv", cyber_eps
    )] == [103]

    hm_eps = [
        {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Hairy Maclary from Donaldson's Dairy", "hasFile": False},
        {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "title": "Slinky Malinki", "hasFile": False},
        {"id": 3, "seasonNumber": 1, "episodeNumber": 3, "title": "Slinky Malinki, Open the Door", "hasFile": False},
    ]
    assert [e["id"] for e in fixes._match_sonarr_episodes("/tv/Hairy Maclary/Slinky Malinki.avi", hm_eps)] == [2]
    assert [e["id"] for e in fixes._match_sonarr_episodes("/tv/Hairy Maclary/Slinky Malinki, Open the Door.avi", hm_eps)] == [3]

    # Live _import_episode duplicate guard (South Park S27E06 -> already tracked S28E01)
    cfg = _make_cfg(tmp_path)
    sp_file = tmp_path / "TV" / "South Park" / "Season 27" / "South Park S27E06 Twisted Christian 1080p WEB.mkv"
    sp_file.parent.mkdir(parents=True)
    sp_file.write_bytes(b"0" * 512)
    sp_eps = [
        {"id": 45777, "seasonNumber": 28, "episodeNumber": 1, "title": "Twisted Christian", "hasFile": True, "episodeFileId": 14725},
        {"id": 45221, "seasonNumber": 27, "episodeNumber": 5, "title": "Conflict of Interest", "hasFile": True, "episodeFileId": 14669},
    ]

    class FakeSonarrDup:
        def __init__(self, *args, **kwargs):
            pass

        def manual_import(self, folder, sid):
            return [{"path": str(sp_file), "episodes": [], "quality": {"quality": {"id": 0, "name": "Unknown"}}, "rejections": []}]

        def episodes(self, sid):
            return sp_eps

        def manual_import_files(self, files):
            raise AssertionError("Must not import duplicate episode!")

    with patch.object(fixes, "Sonarr", FakeSonarrDup):
        res = fixes._import_episode(
            cfg,
            {"id": "sp", "group": "missing_radarr", "title": "South Park S27E06", "series_id": 542, "media": "tv", "path": str(sp_file)},
            str(sp_file),
        )
    assert res["status"] == "Needs attention"
    assert "Duplicate of S28E01 (Twisted Christian)" in res["detail"]


def test_apply_tv_imports_unmatched_episodes_after_add(tmp_path):
    cfg = _make_cfg(tmp_path)
    show_dir = tmp_path / "TV" / "Hairy Maclary"
    show_dir.mkdir(parents=True)
    ep1 = show_dir / "Slinky Malinki.avi"
    ep2 = show_dir / "Slinky Malinki, Open the Door.avi"
    ep1.write_bytes(b"1" * 100)
    ep2.write_bytes(b"2" * 100)

    state = {"imported": False, "batch": []}

    class FakeSonarr:
        def __init__(self, *args, **kwargs):
            pass

        def rescan(self, sid):
            return {"id": 1}

        def episode_files(self, sid):
            return [{"path": str(ep1)}, {"path": str(ep2)}] if state["imported"] else []

        def episodes(self, sid):
            return [
                {"id": 10, "seasonNumber": 1, "episodeNumber": 1, "title": "Slinky Malinki", "hasFile": False},
                {"id": 11, "seasonNumber": 1, "episodeNumber": 2, "title": "Slinky Malinki, Open the Door", "hasFile": False},
            ]

        def manual_import(self, folder, sid):
            return [
                {"path": str(ep1), "episodes": [], "quality": {"quality": {"id": 0}}, "rejections": []},
                {"path": str(ep2), "episodes": [], "quality": {"quality": {"id": 0}}, "rejections": []},
            ]

        def manual_import_files(self, batch):
            state["batch"] = batch
            state["imported"] = True

    with patch.object(fixes, "Sonarr", FakeSonarr), \
         patch.object(fixes, "_add_series", return_value=77), \
         patch.object(fixes, "_drop_torrent_keep_file"), \
         patch.object(fixes, "_scan_plex"), \
         patch.object(fixes, "IMPORT_WAIT_SECONDS", 0.2), \
         patch.object(fixes, "IMPORT_POLL_SECONDS", 0.05):
        res = fixes._apply_tv(
            cfg,
            {"id": "hm", "group": "not_in_radarr", "title": "Hairy Maclary", "media": "tv", "path": str(show_dir), "section_id": "2"},
            str(show_dir),
        )
    assert res["status"] == "Fixed"
    assert sorted(b["episodeIds"][0] for b in state["batch"]) == [10, 11]
    assert all(b["quality"]["quality"]["id"] == 1 for b in state["batch"])
    assert all(b["languages"] == [{"id": 1, "name": "English"}] for b in state["batch"])


def test_anaconda_no_false_ambiguity_and_unscannable_tv_warning(tmp_path):
    mv = tmp_path / "Movies" / "Anaconda.2025.mkv"
    mv.parent.mkdir(parents=True)
    mv.write_bytes(b"a" * 1024)
    dup_tv = tmp_path / "TV" / "BBC" / "Zog.mp4"
    dup_tv.parent.mkdir(parents=True)
    dup_tv.write_bytes(b"z" * 2048)
    mv_zog = tmp_path / "Movies" / "Zog" / "Zog.mp4"
    mv_zog.parent.mkdir(parents=True)
    mv_zog.write_bytes(b"z" * 2048)
    hm_tv = tmp_path / "TV" / "Hairy Maclary" / "Slinky Malinki.avi"
    hm_tv.parent.mkdir(parents=True)
    hm_tv.write_bytes(b"h" * 512)

    payloads = {
        "radarr_movies.json": [{
            "id": 1034, "title": "Anaconda", "year": 1997,
            "tmdbId": 9360, "imdbId": "tt0118615", "hasFile": True,
            "path": str(tmp_path / "Movies" / "Anaconda (1997)"),
            "movieFile": {"path": str(tmp_path / "Movies" / "Anaconda (1997)" / "a.mkv")},
        }],
        "plex_catalog.json": [
            {
                "rating_key": "270844", "title": "Anaconda", "year": 2025,
                "guids": ["imdb://tt33244668", "tmdb://1234731"],
                "files": [str(mv)], "section_id": "1", "plex_deleted": False,
            },
            {
                "rating_key": "999", "title": "Zog", "year": 2018,
                "guids": ["tmdb://555"],
                "files": [str(mv_zog)], "section_id": "1", "size": 2048, "plex_deleted": False,
            },
        ],
        "tv_files.json": {
            "plex_paths": [],
            "shows": [
                {"folder": str(dup_tv.parent), "title": "BBC", "year": 0, "managed": True, "section_id": "2", "files": [{"path": str(dup_tv)}]},
                {"folder": str(hm_tv.parent), "title": "Hairy Maclary", "year": 0, "managed": True, "section_id": "2", "files": [{"path": str(hm_tv)}]},
            ],
            "files": [
                {"path": str(dup_tv), "folder": str(dup_tv.parent)},
                {"path": str(hm_tv), "folder": str(hm_tv.parent)},
            ],
        },
        "sonarr_series.json": [],
        "sonarr_files.json": [],
    }
    found = fixes.detect(payloads)
    by_title = {it["title"]: it for g in found["groups"] for it in g["items"]}
    ana = by_title["Anaconda"]
    assert ana["ambiguous"] is False
    assert ana["selectable"] is True
    assert ana["warning"] == ""
    assert ana["movie_section_id"] == "1"

    zog = by_title["BBC · Zog"]
    assert zog["warning_kind"] == "unscannable_tv"
    assert zog["selectable"] is True
    assert "Duplicate of a file already in Plex Movies" in zog["warning"]

    hm = by_title["Hairy Maclary · Slinky Malinki"]
    assert hm["warning_kind"] == "unscannable_tv"
    assert hm["selectable"] is True
    assert "no SxxExx" in hm["warning"]


def test_imdb_and_exact_tv_auto_match_and_short_unnumbered_plex_poll(tmp_path):
    cfg = _make_cfg(tmp_path)
    store = Store(cfg.db_path)
    try:
        class FakeRadarrImdb:
            def __init__(self, *args, **kwargs):
                pass

            def lookup(self, term):
                if term == "imdb:tt0087544":
                    return [{"tmdbId": 81, "imdbId": "tt0087544", "title": "Warriors of the Wind", "year": 1984, "images": []}]
                return []

        class FakeSonarrTv:
            def __init__(self, *args, **kwargs):
                pass

            def lookup(self, term):
                if "Hairy" in term:
                    return [
                        {"tvdbId": 81861, "title": "Hairy Maclary", "year": 1996, "network": "ABC", "images": []},
                        {"tvdbId": 398995, "title": "Hairy Scary", "year": 2008, "network": "Other", "images": []},
                    ]
                return [
                    {"tvdbId": 266518, "title": "BBC: Elements", "year": 2013, "images": []},
                    {"tvdbId": 79660, "title": "BBC Documentaries", "year": 1936, "images": []},
                ]

        found = {
            "groups": [{
                "key": "not_in_radarr",
                "items": [
                    {
                        "id": "m-nausicaa", "media": "movie", "title": "Nausicaä of the Valley of the Wind",
                        "year": 1984, "guids": ["imdb://tt0087544"],
                        "warning": "Plex has no TMDb id for this film, so Radarr cannot add it safely.",
                        "ambiguous": True, "selectable": False,
                    },
                    {
                        "id": "tv-hm", "media": "tv", "title": "Hairy Maclary", "year": 0,
                        "warning": "Matched by title only. Check this is the right show.",
                        "ambiguous": True, "selectable": False,
                    },
                    {
                        "id": "tv-bbc", "media": "tv", "title": "BBC", "year": 0,
                        "warning": "Matched by title only. Check this is the right show.",
                        "ambiguous": True, "selectable": False,
                    },
                ],
            }]
        }
        with patch.object(fixes, "Radarr", FakeRadarrImdb), patch.object(fixes, "Sonarr", FakeSonarrTv):
            out = fixes.enrich_warnings(cfg, store, found)
        by_id = {it["id"]: it for it in out["groups"][0]["items"]}
        assert by_id["m-nausicaa"]["tmdb_id"] == "81"
        assert by_id["m-nausicaa"]["selectable"] is True
        assert by_id["tv-hm"]["tvdb_id"] == "81861"
        assert by_id["tv-hm"]["selectable"] is True
        assert by_id["tv-bbc"]["selectable"] is False
        assert by_id["tv-bbc"]["warning_kind"] == "confirm_show"

        # Legacy cached TV entry saved before tv_checked existed should still upgrade cleanly.
        import time as _t
        store.save_fix_lookup_cache({
            "tv-hm-legacy": {
                "ts": int(_t.time()),
                "media": "tv",
                "query": "Hairy Maclary",
                "confident": None,
                "candidates": [
                    {"tvdb_id": "81861", "title": "Hairy Maclary", "year": 1996},
                    {"tvdb_id": "398995", "title": "Hairy Scary", "year": 2008},
                ],
            }
        })
        legacy_found = {
            "groups": [{
                "key": "not_in_radarr",
                "items": [{
                    "id": "tv-hm-legacy", "media": "tv", "title": "Hairy Maclary", "year": 0,
                    "warning": "Matched by title only. Check this is the right show.",
                    "ambiguous": True, "selectable": False,
                }],
            }]
        }
        legacy_out = fixes.enrich_warnings(cfg, store, legacy_found)
        hm_leg = legacy_out["groups"][0]["items"][0]
        assert hm_leg["tvdb_id"] == "81861"
        assert hm_leg["selectable"] is True

        # Unnumbered TV file in _fix_missing_plex gives actionable message promptly
        ep_path = tmp_path / "TV" / "BBC" / "Zog.mp4"
        ep_path.parent.mkdir(parents=True)
        ep_path.write_bytes(b"0")
        with patch.object(fixes, "_scan_plex"), \
             patch.object(fixes, "PLEX_UNNUMBERED_TV_WAIT_SECONDS", 0.05), \
             patch.object(fixes, "PLEX_SCAN_POLL_SECONDS", 0.02), \
             patch.object(plex, "section_has_file", return_value=False):
            res = fixes._fix_missing_plex(
                cfg, {"id": "zog", "media": "tv", "title": "BBC · Zog", "section_id": "2"},
                str(ep_path), str(ep_path.parent),
            )
        assert res["status"] == "Needs attention"
        assert "no SxxExx episode number" in res["detail"]
    finally:
        store.close()


def test_universal_and_bulk_ignore_api_and_template(tmp_path):
    cfg = _make_cfg(tmp_path)
    store = Store(cfg.db_path)
    mon = Monitor(cfg, store)
    app = create_app(cfg, store, mon)
    client = app.test_client()
    fixes.reset_fixture_state()
    try:
        html = client.get("/headroom/fixes?_full=1").data.decode("utf-8")
        assert "data-fix-dock-ignore" in html
        # Regular active rows in missing_plex / missing_radarr / not_in_radarr expose Ignore button
        assert 'data-fix-ignore="fix-odyssey"' in html
        assert 'data-fix-ignore="fix-hunger"' in html
        assert 'data-fix-ignore="fix-plex-only"' in html

        with client.session_transaction() as sess:
            sess["csrf"] = "tok"
        resp = client.post(
            "/headroom/api/fixes/ignore",
            data=json.dumps({"ids": ["fix-odyssey", "fix-hunger"], "ignored": True}),
            content_type="application/json",
            headers={"X-CSRF-Token": "tok"},
        )
        assert resp.status_code == 200
        body = json.loads(resp.data)
        assert body["ok"] is True
        assert body["ids"] == ["fix-odyssey", "fix-hunger"]
        assert len(body["items"]) == 2
        assert {it["group_label"] for it in body["items"]} == {"Missing in Plex", "Not imported"}

        # Un-ignore batch
        resp2 = client.post(
            "/headroom/api/fixes/ignore",
            data=json.dumps({"ids": ["fix-odyssey", "fix-hunger"], "ignored": False}),
            content_type="application/json",
            headers={"X-CSRF-Token": "tok"},
        )
        assert resp2.status_code == 200
        assert json.loads(resp2.data)["ignored"] is False
    finally:
        fixes.reset_fixture_state()
        store.close()
