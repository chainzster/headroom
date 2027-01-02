"""Tests for TV H.264 detection, mount-safe Plex trash cleanup, and swap quality ranking."""

import io
import json
import time
import urllib.parse
import urllib.request
from types import SimpleNamespace

from headroom import library, plex, replace
from headroom.preview import model
from headroom.storage import Store

G = 1024 ** 3


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, content_type: str = "text/xml;charset=utf-8"):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}
        self.status = 200


def _install_urlopen(monkeypatch, handler):
    calls = []

    def urlopen(req, timeout=None):
        assert isinstance(req, urllib.request.Request)
        parsed = urllib.parse.urlsplit(req.full_url)
        query = urllib.parse.parse_qs(parsed.query)
        calls.append((req.get_method(), parsed.path, query))
        return handler(req.get_method(), parsed.path, query)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return calls


def test_tv_h264_and_mixed_season_detected_from_sonarr_episodes(monkeypatch):
    # Minimal live-shaped snapshot where preview_flags has blank TV codec
    # (matching old Plex show-level metadata) and sonarr_episodes has real per-episode codecs.
    now = int(time.time())
    payloads = {
        "radarr_movies.json": [],
        "sonarr_series.json": [
            {
                "id": 42,
                "title": "Sample Show",
                "year": 2024,
                "status": "continuing",
                "runtime": 45,
                "statistics": {"sizeOnDisk": 32 * G, "episodeFileCount": 7},
                "seasons": [
                    {"seasonNumber": 1, "monitored": True, "statistics": {"sizeOnDisk": 16 * G, "episodeFileCount": 4, "episodeCount": 4, "totalEpisodeCount": 4}},
                    {"seasonNumber": 2, "monitored": True, "statistics": {"sizeOnDisk": 16 * G, "episodeFileCount": 3, "episodeCount": 3, "totalEpisodeCount": 3}},
                    {"seasonNumber": 3, "monitored": True, "statistics": {"sizeOnDisk": 20 * G, "episodeFileCount": 2, "episodeCount": 2, "totalEpisodeCount": 2}},
                ],
                "images": [],
            }
        ],
        "sonarr_episodes.json": {
            "42": {
                "file_meta": [
                    # Season 1: all 4 episodes H.264 (16 GB total, ~180 min)
                    {"season": 1, "bytes": 4 * G, "codec": "x264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    {"season": 1, "bytes": 4 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    {"season": 1, "bytes": 4 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    {"season": 1, "bytes": 4 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    # Season 2: mixed — 2 H.264 (14 GB) + 1 HEVC (2 GB)
                    {"season": 2, "bytes": 7 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    {"season": 2, "bytes": 7 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    {"season": 2, "bytes": 2 * G, "codec": "hevc", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "45:00"},
                    # Season 3: mixed 4K — 1 large H.264 (12 GB) + 1 HEVC (8 GB)
                    {"season": 3, "bytes": 12 * G, "codec": "h264", "resolution": "2160p", "quality": "WEBDL-2160p", "runtime": "45:00"},
                    {"season": 3, "bytes": 8 * G, "codec": "hevc", "resolution": "2160p", "quality": "WEBDL-2160p", "runtime": "45:00"},
                ]
            }
        },
        "sonarr_files.json": {},
        "preview_flags.json": {
            "kept": [],
            "no_poster": [],
            "season_quality": {
                "season-42-1": {"quality": "", "codec": "", "resolution": "1080p"},
                "season-42-2": {"quality": "", "codec": "", "resolution": "1080p"},
                "season-42-3": {"quality": "", "codec": "", "resolution": "2160p"},
            },
            "history_incomplete": False,
        },
        "get_history.json": {"response": {"data": {"data": []}}},
        "get_libraries_table.json": {"response": {"data": {"data": []}}},
        "get_users_table.json": {"response": {"data": {"data": []}}},
        "get_library_media_info_movies.json": {"response": {"data": {"data": []}}},
        "get_library_media_info_shows.json": {"response": {"data": {"data": []}}},
        "get_library_media_info_seasons.json": {"response": {"data": {"data": []}}},
        "torrents.json": [],
    }
    monkeypatch.setattr(model, "_RUNTIME", {"payloads": payloads, "now": now, "view": None, "live": True})
    monkeypatch.setattr(model, "_optional_payload", lambda name, default=None: payloads.get(name, default))
    monkeypatch.setattr(model, "_load", lambda name: payloads.get(name, {}))
    try:
        built = model.build_library()
        entries = built["entries"]
        assert len(entries) == 1
        s1, s2, s3 = entries[0]["seasons"]
        assert s1["codec"] in ("X264", "H264")
        assert s1["_h264_episodes"] == 4
        assert s1["_total_episodes"] == 4
        assert s2["_h264_episodes"] == 2
        assert s2["_total_episodes"] == 3
        assert s2["_h264_bytes"] == 14 * G
        assert s3["_h264_episodes"] == 1
        assert s3["_total_episodes"] == 2

        look = model.build_look(entries)
        older = {row["id"]: row for row in look["h264"]["items"]}
        assert "season-42-1" in older
        assert "season-42-2" in older
        assert "season-42-3" in older
        assert older["season-42-1"]["codec"] == "H.264"
        assert older["season-42-2"]["codec"] == "H.264"
        assert "2 of 3 H.264" in older["season-42-2"]["subtitle"]
        assert older["season-42-2"]["saving_bytes"] > 0
        assert "1 of 2 H.264" in older["season-42-3"]["subtitle"]

        uhd = {row["id"]: row for row in look["uhd"]["items"]}
        assert "season-42-3" in uhd
        assert uhd["season-42-3"]["subtitle"] == "Season 3"
        assert "saving_bytes" not in uhd["season-42-3"]

        model._RUNTIME["view"] = {"entries": entries}
        ep_entry = replace._entry("season-42-2")
        assert ep_entry["_runtime_min"] == 135
        assert ep_entry["_resolution"] == "1080p"
    finally:
        model._RUNTIME.update({"payloads": None, "now": None, "view": None, "live": False})


def test_season_quality_from_episodes_aggregates_codecs_and_runtime():
    series = [{"id": 10, "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}]
    plex_for_show = {10: {"video_resolution": "1080", "video_codec": ""}}
    ep_cache = {
        "10": {
            "file_meta": [
                {"season": 1, "bytes": 5 * G, "codec": "h264", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "50:00"},
                {"season": 1, "bytes": 2 * G, "codec": "hevc", "resolution": "1080p", "quality": "WEBDL-1080p", "runtime": "50:00"},
            ]
        }
    }
    sq = library._season_quality_from_episodes(series, plex_for_show, ep_cache)
    assert sq["season-10-1"]["codec"] == "H264"
    assert sq["season-10-1"]["h264_bytes"] == 5 * G
    assert sq["season-10-1"]["h264_episodes"] == 1
    assert sq["season-10-1"]["total_episodes"] == 2
    assert sq["season-10-1"]["h264_runtime_min"] == 50
    assert sq["season-10-2"]["codec"] == ""
    assert "h264_episodes" not in sq["season-10-2"]


def test_episode_bundle_skips_already_hevc_episodes_when_efficient():
    searched = []

    class FakeSonarr:
        def episodes(self, series_id, include_file=True):
            return [
                {
                    "id": 1, "seasonNumber": 2, "runtime": 45, "hasFile": True,
                    "episodeFile": {
                        "id": 101, "size": 4 * G, "path": "/tv/Show/s02e01.mkv",
                        "mediaInfo": {"videoCodec": "h264", "runTime": "45:00"},
                    },
                },
                {
                    "id": 2, "seasonNumber": 2, "runtime": 45, "hasFile": True,
                    "episodeFile": {
                        "id": 102, "size": 1 * G, "path": "/tv/Show/s02e02.mkv",
                        "mediaInfo": {"videoCodec": "hevc", "runTime": "45:00"},
                    },
                },
            ]

        def releases(self, episode_id):
            searched.append(episode_id)
            return [
                {
                    "guid": "ep-%d-hevc" % episode_id,
                    "indexerId": 1,
                    "title": "Sample.Show.S02E01.1080p.WEB-DL.DDP5.1.H265-NTb",
                    "size": int(1.5 * G),
                    "seeders": 10,
                    "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                    "rejected": False,
                }
            ]

    replace._DIAG.set({"groups": [], "fallback": [], "service": "Sonarr"})
    try:
        rows = replace._episode_bundle(
            FakeSonarr(), 42, 2, 5 * G, 1080, efficient=True, target=None,
            expected=None, hdr=False, swap=False, basis=None,
        )
    finally:
        replace._DIAG.set(None)
    assert searched == [1]
    assert len(rows) == 1
    assert rows[0]["episode_ids"] == [1]
    assert rows[0]["saved_bytes"] == 4 * G - int(1.5 * G)


def test_plex_empty_trash_uses_put_and_respects_root_and_verify_guards(tmp_path, monkeypatch):
    live_root = tmp_path / "Movies"
    live_root.mkdir()
    (live_root / "Film.mkv").write_bytes(b"ok")
    stale_root = tmp_path / "tv_stale"
    real_tv_root = tmp_path / "TV"
    real_tv_root.mkdir()
    (real_tv_root / "Show").mkdir()
    empty_root = tmp_path / "Unmounted"
    empty_root.mkdir()

    xml = (
        '<MediaContainer>'
        '<Directory key="1" type="movie" title="Movies"><Location path="%s"/></Directory>'
        '<Directory key="2" type="show" title="TV Shows">'
        '<Location path="%s"/><Location path="%s"/>'
        '</Directory>'
        '<Directory key="3" type="movie" title="Offline"><Location path="%s"/></Directory>'
        '</MediaContainer>' % (live_root, stale_root, real_tv_root, empty_root)
    ).encode("utf-8")

    def handler(method, path, query):
        if path == "/library/sections":
            return _Resp(xml)
        return _Resp(b"")

    calls = _install_urlopen(monkeypatch, handler)

    # One real root live alongside a stale missing root should still succeed.
    assert plex.safe_refresh_and_empty_trash(
        "http://plex.local:32400", "tok", section_id="2", delay=0) is True
    assert ("PUT", "/library/sections/2/emptyTrash", {}) in calls

    # All roots empty/unmounted must skip emptyTrash.
    calls.clear()
    assert plex.safe_refresh_and_empty_trash(
        "http://plex.local:32400", "tok", section_id="3", delay=0) is False
    assert not any(path.endswith("/emptyTrash") for _, path, _ in calls)

    # Missing verify_paths must skip emptyTrash even when section root is live.
    calls.clear()
    assert plex.safe_refresh_and_empty_trash(
        "http://plex.local:32400", "tok", section_id="1",
        verify_paths=[str(tmp_path / "does_not_exist.mkv")], delay=0) is False
    assert not any(path.endswith("/emptyTrash") for _, path, _ in calls)


def test_swap_completion_triggers_plex_refresh(tmp_path, monkeypatch):
    cfg = SimpleNamespace(base_url="/headroom", library_source="live", origin="",
                          radarr_url="http://radarr", radarr_api_key="r",
                          sonarr_url="http://sonarr", sonarr_api_key="s", tr_enabled=False)
    store = Store(tmp_path / "headroom.db")
    store.save_replace_job("movie-1", {
        "title": "Wildwood", "state": "downloading", "current_bytes": 10 * G,
        "guid": "g1", "at": time.time(),
    })
    refreshed = []
    monkeypatch.setattr(library, "source_of", lambda c: "live")
    monkeypatch.setattr(library, "published_view", lambda s: {"entries": [{"id": "movie-1", "title": "Wildwood", "bytes": 10 * G}]})
    monkeypatch.setattr(library, "invalidate", lambda: None)
    monkeypatch.setattr(library, "mark_dirty", lambda *a, **k: None)
    monkeypatch.setattr(replace, "_current_bytes", lambda c, i: 3 * G)
    monkeypatch.setattr(replace, "_refresh_plex_after_swap", lambda c, i, **k: refreshed.append(i))

    done = replace._advance_swap_locked(cfg, store, "movie-1")
    assert done is True
    assert refreshed == ["movie-1"]
    saved = store.replace_jobs()["movie-1"]
    assert saved["state"] == "grabbed"
    assert saved["new_bytes"] == 3 * G
    assert saved["saved_bytes"] == 7 * G


def test_plex_refresh_scopes_section_auto_matches_and_restores_added_at(tmp_path, monkeypatch):
    movies_root = tmp_path / "Movies"
    movie_dir = movies_root / "28 Years Later The Bone Temple (2026)"
    movie_dir.mkdir(parents=True)
    new_file = movie_dir / "28 Years Later (2026).mkv"
    new_file.write_bytes(b"video")
    sports_root = tmp_path / "Sports"
    sports_root.mkdir()
    (sports_root / "Game.mkv").write_bytes(b"game")

    sections_xml = (
        '<MediaContainer>'
        '<Directory key="1" type="movie" title="Movies"><Location path="%s"/></Directory>'
        '<Directory key="4" type="movie" title="Sports"><Location path="%s"/></Directory>'
        '</MediaContainer>' % (movies_root, sports_root)
    ).encode("utf-8")

    state = {"matched": False, "added_at": 1798838604}

    def _section_all_xml():
        guid = "plex://movie/66233b1bb07ed996b70874e5" if state["matched"] else "local://296603"
        return (
            '<MediaContainer>'
            '<Video ratingKey="296603" type="movie" title="28 Years Later the Bone Temple" '
            'year="2026" guid="%s" addedAt="%d">'
            '<Media><Part file="%s"/></Media>'
            '</Video>'
            '</MediaContainer>' % (guid, state["added_at"], new_file)
        ).encode("utf-8")

    matches_xml = (
        '<MediaContainer>'
        '<SearchResult guid="plex://movie/66233b1bb07ed996b70874e5" name="28 Years Later: The Bone Temple" year="2026"/>'
        '</MediaContainer>'
    ).encode("utf-8")

    def handler(method, path, query):
        if path == "/library/sections":
            return _Resp(sections_xml)
        if path == "/library/sections/1/all" and method == "GET":
            return _Resp(_section_all_xml())
        if path == "/library/sections/1/all" and method == "PUT":
            state["added_at"] = int(query["addedAt.value"][0])
            return _Resp(b"")
        if path == "/library/metadata/296603/matches":
            return _Resp(matches_xml)
        if path == "/library/metadata/296603/match" and method == "PUT":
            state["matched"] = True
            return _Resp(b"")
        return _Resp(b"")

    calls = _install_urlopen(monkeypatch, handler)

    ok = plex.safe_refresh_and_empty_trash(
        "http://plex.local:32400", "tok",
        media_type="movie",
        folder=str(movie_dir),
        verify_paths=[str(new_file)],
        delay=0,
        title="28 Years Later: The Bone Temple",
        year=2026,
        orig_added_at=1798754711,
        wait_for_scan=True,
        poll_timeout=1.0,
    )
    assert ok is True
    # Only section 1 (Movies) refreshed & emptied — section 4 (Sports) never touched!
    assert any(m == "GET" and p == "/library/sections/1/refresh" and q.get("path") == [str(movie_dir)] for m, p, q in calls)
    assert not any("/sections/4/" in p for _, p, _ in calls)
    # Auto-matched local:// item BEFORE emptyTrash
    match_idx = next(i for i, (m, p, _) in enumerate(calls) if m == "PUT" and p == "/library/metadata/296603/match")
    trash_idx = next(i for i, (m, p, _) in enumerate(calls) if m == "PUT" and p == "/library/sections/1/emptyTrash")
    assert match_idx < trash_idx
    # Restored original addedAt
    assert state["added_at"] == 1798754711

    # skip_empty_trash=True still refreshes and preserves addedAt without emptying trash
    calls.clear()
    state["added_at"] = 1798838604
    ok_skip = plex.safe_refresh_and_empty_trash(
        "http://plex.local:32400", "tok",
        media_type="movie",
        folder=str(movie_dir),
        verify_paths=[str(new_file)],
        delay=0,
        title="28 Years Later: The Bone Temple",
        year=2026,
        orig_added_at=1798754711,
        skip_empty_trash=True,
        wait_for_scan=True,
        poll_timeout=1.0,
    )
    assert ok_skip is True
    assert not any(p.endswith("/emptyTrash") for _, p, _ in calls)
    assert state["added_at"] == 1798754711


def test_refresh_plex_after_swap_defers_trash_when_sibling_active(tmp_path, monkeypatch):
    movie_dir = tmp_path / "Movies" / "Film A (2024)"
    movie_dir.mkdir(parents=True)
    new_file = movie_dir / "Film A (2024).mkv"
    new_file.write_bytes(b"data")

    cfg = SimpleNamespace(
        base_url="/headroom", library_source="live", origin="",
        radarr_url="http://radarr", radarr_api_key="rk",
        sonarr_url="http://sonarr", sonarr_api_key="sk", tr_enabled=False,
    )
    store = Store(tmp_path / "headroom.db")
    store.save_replace_job("movie-10", {
        "title": "Film A", "state": "grabbed", "plex_added_at": 1700000000,
    })
    store.save_replace_job("movie-11", {
        "title": "Film B", "state": "downloading", "background": True,
    })

    class FakeRadarr:
        def __init__(self, *a, **k):
            pass
        def movie(self, mid):
            return {
                "id": mid, "title": "Film A", "year": 2024,
                "path": str(movie_dir),
                "added": "2023-05-01T10:00:00Z",
                "movieFile": {"path": str(new_file)},
            }

    class SyncThread:
        def __init__(self, target, **kwargs):
            self._target = target
        def start(self):
            self._target()

    seen = []
    monkeypatch.setattr(library, "source_of", lambda c: "live")
    monkeypatch.setattr(replace, "Radarr", FakeRadarr)
    monkeypatch.setattr(replace.threading, "Thread", SyncThread)
    monkeypatch.setattr("headroom.fixes.plex_access", lambda c: ("http://plex.local", "tok"))
    monkeypatch.setattr(plex, "safe_refresh_and_empty_trash", lambda *a, **kw: (seen.append(kw), True)[1])

    replace._refresh_plex_after_swap(cfg, "movie-10", store=store)
    assert len(seen) == 1
    assert seen[0]["folder"] == str(movie_dir)
    assert seen[0]["title"] == "Film A"
    assert seen[0]["year"] == 2024
    assert seen[0]["orig_added_at"] == 1700000000
    assert seen[0]["skip_empty_trash"] is True
    assert seen[0]["wait_for_scan"] is True
    assert "deferred" in store.replace_jobs()["movie-10"]["services"]["plex"]["detail"].lower()

    # Once sibling completes, emptyTrash is no longer deferred
    store.save_replace_job("movie-11", {"title": "Film B", "state": "grabbed"})
    replace._refresh_plex_after_swap(cfg, "movie-10", store=store)
    assert len(seen) == 2
    assert seen[1]["skip_empty_trash"] is False
    store.close()


def test_quality_ranking_prefers_healthy_webdl_atmos_over_micro_webrip_and_keeps_bone_titles():
    runtime_min = 106
    rows = [
        {
            "guid": "yts",
            "title": "Paddington.in.Peru.2024.1080p.WEBRip.x265.10bit.AAC5.1-[YTS.MX]",
            "bytes": int(1.89 * G),
            "saved_bytes": int(8.11 * G),
            "resolution": "1080p",
            "quality": "WEBRip-1080p",
            "seeders": 100,
        },
        {
            "guid": "psa",
            "title": "Paddington.in.Peru.2024.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA",
            "bytes": int(1.85 * G),
            "saved_bytes": int(8.15 * G),
            "resolution": "1080p",
            "quality": "WEBRip-1080p",
            "seeders": 80,
        },
        {
            "guid": "starved",
            "title": "Paddington.in.Peru.2024.1080p.WEB-DL.DDP5.1.Atmos.H265-Saon",
            "bytes": int(1.4 * G),  # ~1.9 Mbps < 2.2 Mbps floor
            "saved_bytes": int(8.6 * G),
            "resolution": "1080p",
            "quality": "WEBDL-1080p",
            "seeders": 40,
        },
        {
            "guid": "oldt",
            "title": "Paddington.in.Peru.2024.1080p.MAX.WEB-DL.DDP5.1.H.265-OldT",
            "bytes": int(4.32 * G),
            "saved_bytes": int(5.68 * G),
            "resolution": "1080p",
            "quality": "WEBDL-1080p",
            "seeders": 30,
        },
        {
            "guid": "saon",
            "title": "Paddington.in.Peru.2024.1080p.NF.WEB-DL.DDP5.1.Atmos.HEVC-Saon",
            "bytes": int(3.04 * G),
            "saved_bytes": int(6.96 * G),
            "resolution": "1080p",
            "quality": "WEBDL-1080p",
            "seeders": 25,
        },
    ]
    ranked = replace._rank(list(rows), runtime_min=runtime_min)
    # saon & oldt are healthy WEB-DL DDP5.1; yts (2.55 Mbps) is micro only; starved (1.9 Mbps) & psa (2.49 Mbps < 2.5) are starved
    assert [r["guid"] for r in ranked] == ["saon", "oldt", "yts", "starved", "psa"]
    assert ranked[0]["recommended"] is True

    # Words like "Bone" or "Lama" inside a movie title must not trigger micro-group demotion.
    assert replace._release_group("The.Bone.Collector.1999.1080p.WEB-DL.DDP5.1.H265-NTb") == "ntb"
    assert replace._release_group("The.Lama.2024.1080p.WEBRip.x265-BONE") == "bone"


def test_audio_tier_and_site_prefix_matching():
    for title in (
        "Show.S02.1080p.AMZN.WEBRip.DDP5.1.HEVC-Vyndros",
        "Show.S02.1080p.WEB-DL.DDP2.0.H265-NTb",
        "Movie.2024.1080p.WEB-DL.DD+5.1.x265-FLUX",
        "Movie.1966.1080p.BluRayRip.EAC3.5.1.x265-Lootera",
        "Movie.1966.1080p.BluRay.DD 5 1.x265",
        "Movie.2020.1080p.BluRay.DTS-HD.MA.5.1.x265-QxR",
        "Movie.2024.1080p.NF.WEB-DL.Atmos.HEVC-Saon",
        "Movie.2020.2160p.Remux.TrueHD.7.1.HEVC-FraMeSToR",
    ):
        assert replace._audio_tier({"title": title}) == 0, title

    for title in (
        "Movie.2024.1080p.WEBRip.AAC5.1.x265-Rapta",
        "Movie.2024.1080p.WEBRip.AAC.x265-YTS",
        "Movie.2024.1080p.WEB-DL.x265-Group",
    ):
        assert replace._audio_tier({"title": title}) == 1, title

    for title in (
        "Paddington.in.Peru.2024.1080p.WEBRip.10Bit.DDP5.1.x265-Asiimov",
        "Lost.in.Space.S01.1080p.WEB-DL.DDP5.1.H265-NTb",
        "Back.to.the.Future.1985.1080p.BluRay.x265-QxR",
        "Take.Me.Home.Tonight.2011.1080p.WEB-DL.DD5.1.x265",
    ):
        assert replace._site_prefixed({"title": title}) is False, title

    for title in (
        "www.UIndex.org - First Film 2018 1080p x265-NTb",
        "UIndex.org - First Film 2018 1080p x265-NTb",
        "1337x.to - First Film 2018 1080p x265-NTb",
        "[TorrentGalaxy] First Film 2018 1080p x265-NTb",
    ):
        assert replace._site_prefixed({"title": title}) is True, title


def test_junk_release_blocks_line_audio_and_cam_without_blocking_movie_titled_cam():
    tok = replace._LANGUAGE_CONTEXT.set(({"english"}, "Cam"))
    try:
        assert replace._junk_release({"title": "Cam.2018.1080p.WEB-DL.DDP5.1.H265-NTb"}) is False
        assert replace._junk_release({"title": "Cam.2018.1080p.HDCAM.x265-Group"}) is True
    finally:
        replace._LANGUAGE_CONTEXT.reset(tok)

    tok2 = replace._LANGUAGE_CONTEXT.set(({"english"}, "Predator: Badlands"))
    try:
        assert replace._junk_release({"title": "Predator.Badlands.2025.V2.1080p.WEB-DL.LINE.AUDIO.H264-AOC"}) is True
        assert replace._junk_release({"title": "Predator.Badlands.2025.1080p.HDTS.x265-Group"}) is True
        assert replace._junk_release({"title": "Predator.Badlands.2025.1080p.WEB-DL.KORSUB.x265-Group"}) is True
        assert replace._junk_release({"title": "The.Odyssey.2026.IMAX.1080p.30FPS.RIFEAI.H265.DDP5.1"}) is True
        assert replace._junk_release({"title": "Predator.Badlands.2025.HQ.PreDVD.1080p.x264"}) is True
        assert replace._junk_release({"title": "Predator.Badlands.2025.1080p.AMZN.WEB-DL.DDP5.1.H265-NTb"}) is False
    finally:
        replace._LANGUAGE_CONTEXT.reset(tok2)

    assert replace._blocking_rejections({
        "rejected": True,
        "rejections": [
            "Existing file and the Quality profile does not allow upgrades",
            "Existing file on disk and Quality Profile 'HD-1080p' does not allow upgrades",
        ],
    }) == []
    assert replace._release_group("Juror.2.2024.1080p.WEBRip.x265.AAC-V3SP4EV3R.mkv") == "v3sp4ev3r"


def test_auto_swap_blocks_h264_fallback_micro_starved_and_negative_cf(tmp_path, monkeypatch):
    store = Store(tmp_path / "headroom.db")
    cfg = SimpleNamespace(base_url="/headroom", library_source="live", origin="",
                          radarr_url="http://radarr", radarr_api_key="r",
                          sonarr_url="http://sonarr", sonarr_api_key="s", tr_enabled=False)
    entry = {"id": "movie-1", "title": "Wildwood", "bytes": 8 * G, "_runtime_min": 132, "_resolution": "1080p"}
    monkeypatch.setattr(replace.library, "source_of", lambda c: "live")
    monkeypatch.setattr(replace.library, "activate", lambda c, s=None: "live")
    monkeypatch.setattr(replace, "_entry", lambda item_id: entry)
    monkeypatch.setattr(replace, "_notify", lambda *a, **k: None)
    grabbed = []
    monkeypatch.setattr(replace, "grab", lambda *a, **k: grabbed.append(a))

    def queue_job():
        store.save_replace_job("movie-1", {
            "state": "queued", "background": True, "swap": False, "efficient": True,
            "at": time.time(), "title": "Wildwood", "current_bytes": 8 * G,
        })

    # 1. H.264 fallback must NOT be auto-grabbed on Older format swap
    monkeypatch.setattr(replace, "search", lambda *a, **k: {
        "current_bytes": 8 * G, "runtime_min": 132,
        "releases": [{"guid": "h264-fb", "indexer_id": 1, "title": "Wildwood.2026.1080p.WEB-DL.x264-NTb",
                      "bytes": 4 * G, "saved_bytes": 4 * G, "fallback": True}],
    })
    queue_job()
    replace._bg_one(cfg, store, "movie-1")
    assert grabbed == []
    assert store.replace_jobs()["movie-1"]["state"] == "no_release"
    assert "No HEVC or AV1" in store.replace_jobs()["movie-1"]["message"]

    # 2. Micro-group (YTS), bitrate-starved (< 2.5 Mbps), and negative CF must NOT be auto-grabbed
    monkeypatch.setattr(replace, "search", lambda *a, **k: {
        "current_bytes": 8 * G, "runtime_min": 132,
        "releases": [
            {"guid": "yts", "indexer_id": 1, "title": "Wildwood (2026) 1080p WEBRip 5.1 10Bit x265 -YTS",
             "bytes": int(2.6 * G), "saved_bytes": int(5.4 * G), "resolution": "1080p", "quality": "WEBRip-1080p"},
            {"guid": "starved", "indexer_id": 1, "title": "Wildwood.2026.1080p.WEB-DL.DDP5.1.H265-NTb",
             "bytes": int(1.8 * G), "saved_bytes": int(6.2 * G), "resolution": "1080p", "quality": "WEBDL-1080p"},
            {"guid": "negcf", "indexer_id": 1, "title": "Wildwood.2026.1080p.WEB-DL.DDP5.1.H265-BadCF",
             "bytes": int(4.5 * G), "saved_bytes": int(3.5 * G), "resolution": "1080p", "quality": "WEBDL-1080p",
             "custom_format_score": -1000},
        ],
    })
    queue_job()
    replace._bg_one(cfg, store, "movie-1")
    assert grabbed == []
    assert store.replace_jobs()["movie-1"]["state"] == "no_release"

    # 3. Healthy WEB-DL HEVC passes and gets grabbed
    monkeypatch.setattr(replace, "search", lambda *a, **k: {
        "current_bytes": 8 * G, "runtime_min": 132,
        "releases": [
            {"guid": "good", "indexer_id": 1, "title": "Wildwood.2026.1080p.AMZN.WEB-DL.DDP5.1.H265-POOTLED",
             "bytes": int(4.76 * G), "saved_bytes": int(3.24 * G), "resolution": "1080p", "quality": "WEBDL-1080p",
             "custom_format_score": 125},
        ],
    })
    queue_job()
    replace._bg_one(cfg, store, "movie-1")
    assert len(grabbed) == 1
    assert grabbed[0][3] == "good"


def test_file_is_hdr_preserves_hdr_on_older_format_candidate():
    assert replace._file_is_hdr({"mediaInfo": {"videoDynamicRange": "HDR"}}) is True
    assert replace._file_is_hdr({"mediaInfo": {"videoDynamicRange": "SDR"}, "relativePath": "Film.2024.HDR10.mkv"}) is True
    assert replace._file_is_hdr({"mediaInfo": {"videoDynamicRange": "SDR"}, "relativePath": "Film.2024.1080p.mkv"}) is False
    sdr_rel = {"guid": "sdr", "indexerId": 1, "title": "Film.2024.2160p.WEB-DL.H265-NTb",
               "size": 10 * G, "quality": {"quality": {"name": "WEBDL-2160p", "resolution": 2160}}}
    hdr_rel = {"guid": "hdr", "indexerId": 1, "title": "Film.2024.2160p.WEB-DL.HDR10.H265-NTb",
               "size": 10 * G, "quality": {"quality": {"name": "WEBDL-2160p", "resolution": 2160}}}
    assert replace._candidate(sdr_rel, 20 * G, 2160, min_save=1, hdr=True, swap=False) is None
    assert replace._candidate(hdr_rel, 20 * G, 2160, min_save=1, hdr=True, swap=False) is not None


def test_no_good_swap_excludes_checked_items_from_active_estimates_and_reappears_on_file_change(tmp_path, monkeypatch):
    from headroom.app import create_app
    from headroom.config import Config
    from headroom.monitor import Monitor

    # Unit checks for no_good_swap()
    jobs = {
        "movie-1": {"state": "no_release", "current_bytes": 10 * G, "message": "Only micro-encode releases available"},
        "movie-2": {"state": "no_release", "current_bytes": 10 * G, "can_add": True, "message": "Not in Radarr"},
    }
    assert replace.no_good_swap({"id": "movie-1", "bytes": 10 * G}, jobs) is not None
    assert replace.no_good_swap({"id": "movie-1", "bytes": 12 * G}, jobs) is None  # file changed >2%
    assert replace.no_good_swap({"id": "movie-2", "bytes": 10 * G}, jobs) is None  # can_add stays active

    # Integration check on /reclaim/older and /reclaim/oversized
    cfg = Config(base_url="/headroom", data_dir=str(tmp_path),
                 tautulli_url="http://t", tautulli_api_key="t",
                 sonarr_url="http://s", sonarr_api_key="s",
                 radarr_url="http://r", radarr_api_key="r")
    store = Store(tmp_path / "headroom.db")
    store.save_replace_job("movie-1", {"state": "no_release", "current_bytes": 10 * G,
                                       "message": "Only micro-encode releases available"})
    view = {
        "now": int(time.time()),
        "quota_raw": {"used": 500 * G, "total": 1000 * G, "free": 500 * G, "percent": 50.0,
                      "change_24h": None, "change_7d": None, "ts": int(time.time())},
        "percent_raw": 50.0,
        "entries": [
            {"id": "movie-1", "kind": "movie", "title": "Checked Film", "bytes": 10 * G, "status": "ranked", "kept": False},
            {"id": "movie-2", "kind": "movie", "title": "Active Film", "bytes": 10 * G, "status": "ranked", "kept": False},
        ],
        "oversized": [
            {"id": "movie-1", "kind": "movie", "title": "Checked Film", "bytes": 10 * G, "typical_bytes": 4 * G,
             "savings_bytes": 6 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
            {"id": "movie-2", "kind": "movie", "title": "Active Film", "bytes": 10 * G, "typical_bytes": 4 * G,
             "savings_bytes": 5 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
        ],
        "summary": {"suggested_bytes": 0, "suggested_count": 0, "never_bytes": 0, "never_count": 0,
                    "oversized_bytes": 11 * G, "oversized_count": 2, "categories": [], "junk_bytes": 0},
        "tree": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
        "chart": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
        "report": {"leftovers": {"enabled": False, "error": None, "items": [], "torrents": 0},
                   "junk": [], "files": [], "duplicates": []},
        "scan": {"ts": int(time.time()), "total": 0},
        "look": {
            "h264": {
                "count": 2, "bytes": 20 * G, "saving_bytes": 11 * G,
                "items": [
                    {"id": "movie-1", "kind": "movie", "title": "Checked Film", "bytes": 10 * G,
                     "saving_bytes": 6 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                    {"id": "movie-2", "kind": "movie", "title": "Active Film", "bytes": 10 * G,
                     "saving_bytes": 5 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                ],
            },
            "uhd": {"count": 0, "bytes": 0, "items": []},
            "incomplete": {"count": 0, "bytes": 0, "items": []},
            "duplicates": {"count": 0, "bytes": 0, "items": []},
            "music": {"count": 0, "bytes": 0, "items": []},
        },
        "library_fixes": {"count": 0, "bytes": 0, "groups": []},
        "category_events": [],
        "watch_version": model.WATCH_VERSION,
    }
    monkeypatch.setattr(library, "activate", lambda c, s=None: (model.set_live(True), model.use_runtime(None, view["now"], view), "live")[2])
    monkeypatch.setattr(library, "maybe_ui_refresh", lambda c, s=None: None)
    monkeypatch.setattr(library, "start_warm", lambda *a, **k: None)
    mon = Monitor(cfg, store)
    app = create_app(cfg, store, mon)
    client = app.test_client()

    older_html = client.get("/headroom/reclaim/older").data.decode("utf-8")
    assert "Active Film" in older_html
    assert "Attempted" in older_html
    assert "Manual swap" in older_html
    assert "Try again" in older_html
    assert 'aria-label="Keep Checked Film"' in older_html
    assert "/headroom/activity/swap/movie-1" in older_html
    assert "Only micro-encode releases available" in older_html
    # Estimate must be 5 GB (Active Film only), NOT 11 GB
    assert "5.0" in older_html and "11.0" not in older_html

    over_html = client.get("/headroom/reclaim/oversized").data.decode("utf-8")
    assert "Attempted" in over_html
    assert "Manual swap" in over_html
    assert "Try again" in over_html
    assert 'aria-label="Keep Checked Film"' in over_html
    assert "/headroom/activity/swap/movie-1" in over_html
    assert "Only micro-encode releases available" in over_html
    assert ">1</span> big files" in over_html
    assert "5.0" in over_html and "11.0" not in over_html


