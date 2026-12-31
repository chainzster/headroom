"""Red-team regression tests covering security, integrity, logic, and concurrency fixes."""

from __future__ import annotations

import logging
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

from headroom import (
    auth as auth_mod,
    categories,
    config as cfg_mod,
    fixes,
    library,
    localdb,
    push,
    redact,
    removal,
    replace,
    space,
    tvfiles,
)
from headroom.app import create_app
from headroom.config import Config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store


def _make_app(tmp_path, *, auth=False, live=False, **overrides):
    kwargs = {
        "data_dir": str(tmp_path / "data"),
        "base_url": "/headroom",
        "scan_enabled": False,
        "library_source": "live" if live else "fixture",
    }
    if auth:
        kwargs["username"] = "admin"
        kwargs["password_hash"] = generate_password_hash("StrongPass!1")
    kwargs.update(overrides)
    cfg = Config(**kwargs)
    store = Store(cfg.db_path)
    mon = Monitor(cfg, store)
    app = create_app(cfg, store, mon)
    return app, cfg, store, mon


def test_static_path_traversal_blocked_on_public_gate(tmp_path):
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    assert client.get("/headroom/static/preview/preview.css").status_code == 200
    assert client.get("/headroom/static/app.js").status_code == 401
    with app.test_request_context("/static/preview/icons/../../app.js"):
        assert auth_mod.is_public_request(
            SimpleNamespace(endpoint="static", view_args={"filename": "preview/icons/../../app.js"})
        ) is False
        assert auth_mod.is_public_request(
            SimpleNamespace(endpoint="static", view_args={"filename": "../app.js"})
        ) is False
        assert auth_mod.is_public_request(
            SimpleNamespace(endpoint="static", view_args={"filename": "preview\\icons\\x.png"})
        ) is False


def test_open_redirect_blocked_on_preview_redirect_and_safe_next(tmp_path):
    from urllib.parse import urlparse

    app, _cfg, _store, _mon = _make_app(tmp_path, auth=False)
    client = app.test_client()
    for path in (
        "/headroom/preview//evil.example",
        "/headroom/preview/%2Fevil.example",
        "/headroom/preview/%5Cevil.example",
    ):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in (302, 308)
        loc = resp.headers.get("Location") or ""
        parsed = urlparse(loc)
        assert parsed.netloc in ("", "localhost")
        assert not loc.startswith("//")
        if "%5C" in path:
            assert "evil.example" not in loc
        if resp.status_code == 308:
            hop = client.get(parsed.path, follow_redirects=False)
            assert hop.status_code == 302
            loc2 = hop.headers.get("Location") or ""
            parsed2 = urlparse(loc2)
            assert parsed2.netloc in ("", "localhost")
            assert not loc2.startswith("//")
    assert auth_mod.safe_next_url("//evil.example/x", "/headroom/") == "/headroom/"
    assert auth_mod.safe_next_url("/\\evil.example", "/headroom/") == "/headroom/"
    assert auth_mod.safe_next_url("https://evil.example", "/headroom/") == "/headroom/"
    assert auth_mod.safe_next_url("/other/path", "/headroom/") == "/headroom/"
    assert auth_mod.safe_next_url("/headroom/reclaim?a=1", "/headroom/") == "/headroom/reclaim?a=1"


def test_xff_spoofing_ignored_and_rightmost_trusted_used(tmp_path):
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=True)
    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "198.51.100.5"},
        headers={"X-Forwarded-For": "1.2.3.4"},
    ):
        from flask import request
        assert auth_mod.client_ip(request) == "198.51.100.5"

    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.42"},
    ):
        from flask import request
        assert auth_mod.client_ip(request) == "203.0.113.42"


def test_basic_auth_rate_limited(tmp_path):
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    import base64
    bad_hdr = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode("ascii")}
    for _ in range(4):
        resp = client.get("/headroom/api/status", headers=bad_hdr)
        assert resp.status_code == 401
    blocked = client.get("/headroom/api/status", headers=bad_hdr)
    assert blocked.status_code == 429
    assert int(blocked.headers.get("Retry-After") or "0") > 0


def test_webauthn_challenge_single_use_and_origin_bound():
    tok = auth_mod._store_challenge("abc123", "example.com", "https://example.com", "login")
    assert auth_mod._pop_challenge(tok, "register") is None
    tok2 = auth_mod._store_challenge("xyz789", "example.com", "https://example.com", "login")
    saved = auth_mod._pop_challenge(tok2, "login")
    assert saved is not None
    assert saved["rp_id"] == "example.com"
    assert saved["origin"] == "https://example.com"
    assert auth_mod._pop_challenge(tok2, "login") is None


def test_push_validate_endpoint_blocks_ssrf():
    for bad in (
        "http://push.example/sub",
        "https://localhost/sub",
        "https://127.0.0.1/sub",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/sub",
        "https://[::1]/sub",
        "https://foo.local/sub",
        "https://svc.internal/sub",
        "",
    ):
        err = push.validate_endpoint(bad)
        assert isinstance(err, str) and err, f"expected blocked: {bad}"
    assert push.validate_endpoint("https://push.example/sub") is None


def test_log_redaction_masks_secrets(tmp_path):
    secret = "super-secret-token-xyz-999"
    vapid_pem = "VAPID-PRIVATE-KEY-MATERIAL-123"
    sess_key = "session-key-material-456"
    redact.install([secret, vapid_pem, sess_key])
    record = logging.LogRecord("test", logging.INFO, __file__, 1, f"leak {secret} {vapid_pem} {sess_key}", (), None)
    flt = redact.RedactingFilter([secret, vapid_pem, sess_key])
    assert flt.filter(record) is True
    msg = record.getMessage()
    assert secret not in msg
    assert vapid_pem not in msg
    assert sess_key not in msg


def test_config_preserves_hash_and_semicolon_in_secrets(tmp_path):
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[auth]\n"
        "username = admin\n"
        "password_hash = scrypt:32768:8:1$salt$hashvalue\n"
        "[radarr]\n"
        "url = http://127.0.0.1:7878\n"
        "api_key = abc#def;ghi\n"
        "[library]\n"
        "webhook_token = tok#123;456\n",
        encoding="utf-8",
    )
    cfg = cfg_mod.load_config(str(ini))
    assert cfg.radarr_api_key == "abc#def;ghi"
    assert cfg.library_webhook_token == "tok#123;456"
    assert cfg.password_hash == "scrypt:32768:8:1$salt$hashvalue"


def test_delete_partials_fails_closed_when_transmission_unreachable(tmp_path):
    cfg = Config(
        data_dir=str(tmp_path / "data"),
        library_source="live",
        tr_enabled=True,
        tr_url="http://127.0.0.1:9091",
    )
    store = Store(cfg.db_path)
    p = tmp_path / "downloads" / "movie.mkv.part"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"part")
    fake_plan = {"items": [{"id": "partial-1", "path": str(p), "bytes": 4}], "bytes": 4, "count": 1}
    from headroom import transmission
    with patch("headroom.removal.plan_partials", return_value=fake_plan), \
            patch("headroom.removal.library._torrent_client", return_value=object()), \
            patch("headroom.removal.transmission.list_torrents", side_effect=transmission.TransmissionError("down")):
        with pytest.raises(removal.RemovalError) as exc_info:
            removal.delete_partials(cfg, ["partial-1"], store)
    assert exc_info.value.status == 503


def test_space_paths_under_boundary_safety():
    assert space.paths_under(["/a/b/file.mkv"], ["/a/b"]) is True
    assert space.paths_under(["/a/bar/file.mkv"], ["/a/b"]) is False
    assert space.paths_under(["/a/b"], ["/a/b"]) is True
    assert space.paths_under(["/a/b/../bar/x.mkv"], ["/a/b"]) is False


def test_tvfiles_edge_cases(tmp_path):
    root = tmp_path / "tv"
    show_dir = root / "Sample Show"
    (show_dir / "Season 00").mkdir(parents=True)
    (show_dir / "Season 01").mkdir(parents=True)
    empty_dir = root / "Empty Show"
    empty_dir.mkdir(parents=True)
    ep1 = show_dir / "Season 01" / "Sample.Show.S01E01.mkv"
    ep1.write_bytes(b"a" * 2048)
    hl = show_dir / "Season 01" / "Sample.Show.S01E01.hardlink.mkv"
    os.link(ep1, hl)
    sp = show_dir / "Season 00" / "Sample.Show.S00E01.mkv"
    sp.write_bytes(b"b" * 1024)

    res = tvfiles.walk([str(root)], [], [])
    shows = res.get("shows") or []
    assert len(shows) == 1
    s0_bytes, s0_count = tvfiles.season_bytes(shows[0], 0)
    assert s0_bytes == 1024 and s0_count == 1
    s1_bytes, s1_count = tvfiles.season_bytes(shows[0], 1)
    assert s1_bytes >= 2048 and s1_count == 2


def test_localdb_roll_watch_handles_list_accounts():
    items = {
        "1": {
            "rating_key": "1",
            "metadata_type": 2,
            "watch": {
                "view_count": 1,
                "view_rows": 1,
                "last_viewed_at": 1000,
                "accounts": [{"name": "Alice", "view_count": 1, "last_viewed_at": 1000}],
            },
        },
        "2": {
            "rating_key": "2",
            "parent_id": "1",
            "metadata_type": 4,
            "watch": {
                "view_count": 2,
                "view_rows": 2,
                "last_viewed_at": 2000,
                "accounts": [
                    {"name": "Alice", "view_count": 1, "last_viewed_at": 2000},
                    {"name": "Bob", "view_count": 1, "last_viewed_at": 1500},
                ],
            },
        },
    }
    localdb._roll_watch(items)
    accounts = items["1"]["watch"]["accounts"]
    assert isinstance(accounts, list)
    by_name = {row["name"]: row for row in accounts}
    assert set(by_name) == {"Alice", "Bob"}
    assert by_name["Alice"]["last_viewed_at"] == 2000


def test_categories_from_quota_clamps_non_negative():
    source = {
        "movies_bytes": 600,
        "tv_bytes": 600,
        "music_bytes": -100,
        "downloads_bytes": 200,
        "other_only_bytes": 100,
        "junk_bytes": 50,
    }
    split = categories.from_quota(source, [], used=1000)
    assert all(v >= 0 for v in split.values())


def test_model_resolution_label_parse_ts_plan_args_and_balance_chart():
    assert model.resolution_label("1080p x264") == "1080p"
    assert model.resolution_label("4K HDR") == "2160p"
    assert model.resolution_label("UHD Remux") == "2160p"
    assert model.resolution_label("720p") == "720p"

    assert model.parse_ts("not-a-timestamp") is None
    assert model.parse_ts(float("nan")) is None
    assert model.parse_ts(float("inf")) is None
    assert model.parse_ts(True) is None

    for bad in ("nan", "inf", "-inf", "0", "-5", "abc"):
        _t, _ex, _k, err = model.parse_plan_args(bad, None)
        assert err is not None, f"expected error for {bad}"

    original = {
        "key": "root",
        "name": "Used",
        "bytes": 1000,
        "children": [
            {"key": "movies", "name": "Movies", "bytes": 400},
            {"key": "tv", "name": "TV", "bytes": 300},
        ],
    }
    once = model.balance_chart(original)
    twice = model.balance_chart(once)
    assert len(original["children"]) == 2
    assert sum(c["bytes"] for c in once["children"]) == 1000
    assert sum(c["bytes"] for c in twice["children"]) == 1000
    assert len(once["children"]) == len(twice["children"]) == 3


def test_extra_path_does_not_skip_trailer_park_boys():
    assert library._is_extra_path("/movies/Trailer Park Boys (2001)/Trailer Park Boys (2001).mkv") is False
    assert library._is_extra_path("/movies/Foo (2020)/Foo-trailer.mkv") is True
    assert library._is_extra_path("/movies/Foo (2020)/Sample/abc.mkv") is True
    assert library._is_extra_path("/movies/Foo (2020)/sample.mkv") is True


def test_view_cache_not_mutated_across_requests(tmp_path):
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=False)
    client = app.test_client()
    assert client.get("/headroom/").status_code == 200
    assert client.get("/headroom/reclaim").status_code == 200
    assert client.get("/headroom/api/plan?target_gb=100").status_code == 200
    assert client.get("/headroom/").status_code == 200


def test_malformed_non_dict_json_returns_400_never_500(tmp_path):
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    login = client.post(
        "/headroom/api/auth/login",
        json={"username": "admin", "password": "StrongPass!1"},
    )
    assert login.status_code == 200
    csrf = login.get_json()["csrf"]
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/json"}

    for payload in ("[]", '"hello"', "123"):
        for path in (
            "/headroom/api/auth/login",
            "/headroom/api/push/subscribe",
            "/headroom/api/push/unsubscribe",
            "/headroom/api/push/prefs",
            "/headroom/api/keep",
            "/headroom/api/unkeep",
            "/headroom/api/fixes/plan",
            "/headroom/api/fixes/run",
            "/headroom/api/fixes/match",
            "/headroom/api/fixes/ignore",
            "/headroom/api/remove/plan",
            "/headroom/api/remove",
        ):
            resp = client.post(path, data=payload, headers=headers)
            assert resp.status_code in (400, 401, 403), (path, payload, resp.status_code)


def test_live_fixes_run_requires_password_and_candidates_is_read_only(tmp_path):
    app_live, _cfg_live, _store_live, _mon_live = _make_app(tmp_path / "live", auth=False, live=True)
    cl_live = app_live.test_client()
    cl_live.get("/headroom/")
    with cl_live.session_transaction() as sess:
        sess["csrf"] = "tok-live"
    resp = cl_live.post(
        "/headroom/api/fixes/run",
        json={"ids": ["x"]},
        headers={"X-CSRF-Token": "tok-live"},
    )
    assert resp.status_code == 403

    fixes.reset_fixture_state()
    try:
        app_fix, _cfg_fix, _store_fix, _mon_fix = _make_app(tmp_path / "fix", auth=False, live=False)
        cl_fix = app_fix.test_client()
        before = dict(fixes._FIXTURE_MATCHES)
        found = fixes.fixture_fixes()
        first_id = None
        for grp in found.get("groups") or []:
            if grp.get("items"):
                first_id = grp["items"][0]["id"]
                break
        assert first_id
        cand = cl_fix.get(f"/headroom/api/fixes/candidates?id={first_id}")
        assert cand.status_code == 200
        assert cand.get_json().get("auto_applied") is False
        assert dict(fixes._FIXTURE_MATCHES) == before
    finally:
        fixes.reset_fixture_state()


def test_concurrent_store_wal_writes(tmp_path):
    store = Store(str(tmp_path / "data" / "headroom.db"))
    errors = []

    def worker(idx: int):
        try:
            for i in range(25):
                store.save_setting(f"k-{idx}-{i}", {"v": i})
                store.setting(f"k-{idx}-{i}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    store.close()


def test_concurrent_advance_swap_and_fixes_job_exception_recovery(tmp_path):
    cfg = Config(data_dir=str(tmp_path / "data"), library_source="fixture")
    store = Store(cfg.db_path)
    store.save_replace_job("movie-103", {"state": "queued"})
    results = []
    barrier = threading.Barrier(2)

    def run_swap():
        barrier.wait()
        results.append(replace.advance_swap(cfg, store, "movie-103"))

    t1 = threading.Thread(target=run_swap)
    t2 = threading.Thread(target=run_swap)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert True in results

    with patch("headroom.fixes.apply_fix", side_effect=RuntimeError("boom")):
        fixes._run_job(cfg, store, [{"id": "fix-1", "title": "Bad Fix"}], fixture=False)
    status = fixes.job_status()
    assert status["running"] is False
    assert status["results"][0]["status"] == "Failed"
    assert "boom" in status["results"][0]["detail"]
    store.close()


def test_replace_public_status_strips_internal_blobs_and_overview_caps_entries(tmp_path):
    raw = {
        "jobs": {
            "season-151-5": {
                "state": "downloading",
                "title": "For All Mankind S5",
                "message": "Importing",
                "downloads": {"a": {"tried_guids": ["x" * 1000]}},
                "tried": {"b": ["y" * 500]},
                "guid": "z" * 500,
                "season_imports": ["/a", "/b"],
                "removed_downloads": ["/c"],
                "import_pending": {"command_id": 123, "sources": [{"path": "/a"}]},
                "current_bytes": 1000,
                "saved_bytes": 500,
                "download_status": {"progress": 50},
            }
        },
        "queued": 0,
        "completed": 0,
    }
    slim = replace.public_status(raw)
    job = slim["jobs"]["season-151-5"]
    assert job["state"] == "downloading"
    assert job["import_pending"] is True
    assert job["download_status"] == {"progress": 50}
    for key in ("downloads", "tried", "guid", "season_imports", "removed_downloads"):
        assert key not in job
    # Original payload is not mutated
    assert "downloads" in raw["jobs"]["season-151-5"]

    import json, re
    app, _cfg, _store, _mon = _make_app(tmp_path, auth=False)
    html = app.test_client().get("/headroom/?_full=1").data.decode("utf-8")
    m = re.search(r'<script type="application/json" id="entries-data">(.*?)</script>', html, re.S)
    assert m is not None
    entries = json.loads(m.group(1))
    assert len(entries) <= 20


def test_missing_live_avatar_cleared_and_placeholder_svg_not_cached(tmp_path):
    from headroom import library
    from headroom import preview as preview_mod

    app, cfg, _store, _mon = _make_app(tmp_path, auth=False, live=True)
    avatars = tmp_path / "data" / "avatars"
    avatars.mkdir(parents=True, exist_ok=True)
    (avatars / "42.img").write_bytes(b"\x89PNG\r\n\x1a\nfake")

    assert library.has_avatar(cfg, "42") is True
    assert library.has_avatar(cfg, "4895688") is False

    watchers = [
        {"name": "Cached", "avatar": "/avatar/42"},
        {"name": "Missing", "avatar": "/avatar/4895688"},
    ]
    with app.test_request_context("/headroom/"):
        no_prefix = preview_mod._prefix_avatars(watchers, "")
        assert no_prefix[0]["avatar"] == "/avatar/42"
        assert no_prefix[1]["avatar"] == ""

        prefixed = preview_mod._prefix_avatars(watchers, "/headroom")
        assert prefixed[0]["avatar"] == "/headroom/avatar/42"
        assert prefixed[1]["avatar"] == ""

    client = app.test_client()
    with patch("headroom.library.poster_bytes", return_value=None):
        resp = client.get("/headroom/art/movie-99999")
        assert resp.status_code == 200
        assert "image/svg+xml" in resp.headers.get("Content-Type", "")
        assert resp.headers.get("Cache-Control") == "private, no-cache"

    with patch("headroom.library.poster_bytes", return_value=(b"\xff\xd8\xff\xe0img", "image/jpeg")):
        resp = client.get("/headroom/art/movie-99999")
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "private, max-age=2592000"


def test_save_library_state_partial_updates_preserve_untouched_blobs(tmp_path):
    store = Store(tmp_path / "data" / "headroom.db")
    try:
        store.save_library_state(
            payloads={"p": 1},
            movies=[{"id": 1}],
            series=[{"id": 10}],
            view={"entries": [{"id": "m-1"}]},
            poster_index={"m-1": "thumb"},
        )
        store.save_library_state(dirty="scan")
        state = store.library_state()
        assert state["dirty"] == "scan"
        assert state["view"] == {"entries": [{"id": "m-1"}]}
        assert state["payloads"] == {"p": 1}
        assert state["movies"] == [{"id": 1}]
        assert state["series"] == [{"id": 10}]
        assert store.poster_index() == {"m-1": "thumb"}

        store.save_library_state(poster_index={"a": 1})
        state = store.library_state()
        assert state["payloads"] == {"p": 1}
        assert state["movies"] == [{"id": 1}]
        assert state["series"] == [{"id": 10}]
        assert state["view"] == {"entries": [{"id": "m-1"}]}
        assert store.poster_index() == {"a": 1}

        store.save_library_state(movies=[{"id": 2}])
        state = store.library_state()
        assert state["movies"] == [{"id": 2}]
        assert state["payloads"] == {"p": 1}
        assert state["series"] == [{"id": 10}]
        assert state["view"] == {"entries": [{"id": "m-1"}]}
        assert store.poster_index() is None
    finally:
        store.close()


def test_with_tv_files_preserves_section_guids_and_plex_paths(tmp_path):
    from headroom import library

    tv_root = tmp_path / "TV"
    show_dir = tv_root / "Ted Lasso"
    show_dir.mkdir(parents=True)
    ep1 = show_dir / "Ted.Lasso.S01E01.mkv"
    ep2 = show_dir / "Ted.Lasso.S01E02.mkv"
    ep1.write_bytes(b"ep1")
    ep2.write_bytes(b"ep2")

    payloads = {
        "tv_files.json": {
            "roots": [str(tv_root)],
            "plex_paths": [str(ep1)],
            "shows": [
                {
                    "folder": str(show_dir),
                    "title": "Ted Lasso",
                    "year": 2020,
                    "rating_key": "274107",
                    "in_plex": True,
                    "section_id": "2",
                    "guids": ["tvdb://383203"],
                    "guid": "plex://show/abc",
                    "files": [
                        {"path": str(ep1), "bytes": 3},
                        {"path": str(ep2), "bytes": 3},
                    ],
                }
            ],
            "files": [
                {"path": str(ep1), "bytes": 3, "folder": str(show_dir)},
                {"path": str(ep2), "bytes": 3, "folder": str(show_dir)},
            ],
            "duplicates": [],
        },
        "sonarr_series.json": [],
        "movie_copies.json": [],
    }
    out = library._with_tv_files(payloads)
    tv = out["tv_files.json"]
    assert tv["plex_paths"] == [str(ep1)]
    assert str(ep2) not in tv["plex_paths"]
    assert len(tv["shows"]) == 1
    show = tv["shows"][0]
    assert show["section_id"] == "2"
    assert show["guids"] == ["tvdb://383203"]
    assert show["guid"] == "plex://show/abc"


def test_tv_section_fallback_and_episode_titles_and_strip_year(tmp_path):
    assert fixes._tv_section({
        "tv_files.json": {"shows": [{"section_id": ""}]},
        "get_libraries.json": {"response": {"data": [
            {"section_id": "1", "section_type": "movie"},
            {"section_id": "2", "section_type": "show"},
        ]}},
    }) == "2"
    assert fixes._tv_section({
        "tv_files.json": {"shows": [{"section_id": ""}]},
        "get_libraries.json": [{"section_id": "9", "section_type": "2"}],
    }) == "9"

    assert fixes._strip_trailing_year("Solar System (2024)", 2024) == "Solar System"
    assert fixes._strip_trailing_year("Solar System (2019)", 2024) == "Solar System (2019)"
    assert fixes._strip_trailing_year("(2024)", 2024) == "(2024)"

    bbc_dir = tmp_path / "TV" / "BBC"
    sp_dir = tmp_path / "TV" / "South Park" / "Season 27"
    bbc_dir.mkdir(parents=True)
    sp_dir.mkdir(parents=True)
    snail = bbc_dir / "The.Snail.and.the.Whale.2019.720p.WEB.H264-BaNHaMMER.mkv"
    sp_ep = sp_dir / "South Park S27E06 Twisted Christian.mkv"
    snail.write_bytes(b"snail")
    sp_ep.write_bytes(b"sp")

    payloads = {
        "radarr_movies.json": [],
        "plex_catalog.json": [],
        "plex_movies.json": [],
        "movie_copies.json": [],
        "_torrents": [],
        "get_libraries.json": {"response": {"data": [{"section_id": "2", "section_type": "show"}]}},
        "sonarr_series.json": [{"id": 542, "title": "South Park", "year": 1997}],
        "sonarr_files.json": [],
        "sonarr_episodes.json": {"542": []},
        "tv_files.json": {
            "roots": [str(tmp_path / "TV")],
            "plex_paths": [],
            "shows": [
                {"folder": str(bbc_dir), "title": "BBC", "year": 0, "section_id": "", "managed": False, "files": [{"path": str(snail)}]},
                {"folder": str(tmp_path / "TV" / "South Park"), "title": "South Park", "year": 1997, "section_id": "", "managed": True, "series_id": 542, "files": [{"path": str(sp_ep)}]},
            ],
            "files": [
                {"path": str(snail), "folder": str(bbc_dir), "season": None, "episode": None},
                {"path": str(sp_ep), "folder": str(tmp_path / "TV" / "South Park"), "season": 27, "episode": 6},
            ],
        },
    }
    found = fixes.detect(payloads)
    groups = {g["key"]: g["items"] for g in found["groups"]}
    mp_items = {it["path"]: it for it in groups["missing_plex"]}
    assert mp_items[str(snail)]["section_id"] == "2"
    assert mp_items[str(snail)]["show_title"] == "BBC"
    assert mp_items[str(snail)]["title"].startswith("BBC · The Snail and the Whale")
    mr_items = {it["path"]: it for it in groups["missing_radarr"]}
    assert mr_items[str(sp_ep)]["section_id"] == "2"
    assert mr_items[str(sp_ep)]["show_title"] == "South Park"
    assert mr_items[str(sp_ep)]["title"] == "South Park · S27E06"


def test_tv_candidate_ranking_and_cache_rerank(tmp_path):
    cfg = Config(
        data_dir=str(tmp_path / "data"),
        sonarr_url="http://sonarr.local",
        sonarr_api_key="s",
    )
    raw = [
        {"tvdbId": 100, "title": "Solar System (2019)", "year": 2019, "network": "YouTube"},
        {"tvdbId": 200, "title": "Solar System (2024)", "year": 2024, "network": "BBC Two"},
    ]
    with patch("headroom.fixes.Sonarr.lookup", return_value=raw):
        res = fixes.lookup_candidates(cfg, {
            "media": "tv",
            "title": "Solar System (2024)",
            "year": 2024,
            "path": "/tv/Solar.System.2024.S01",
        })
    assert res["candidates"][0]["tvdb_id"] == "200"
    assert res["candidates"][0]["title"] == "Solar System"
    assert res["candidates"][1]["title"] == "Solar System"
    assert res["candidates"][1]["year"] == 2019

    store = Store(cfg.db_path)
    try:
        store.save_fix_lookup_cache({
            "fix-solar": {
                "ts": int(time.time()),
                "media": "tv",
                "candidates": [
                    {"tvdb_id": "100", "title": "Solar System (2019)", "year": 2019, "network": "YouTube"},
                    {"tvdb_id": "200", "title": "Solar System (2024)", "year": 2024, "network": "BBC Two"},
                ],
            }
        })
        found = {
            "groups": [{
                "key": "not_in_radarr",
                "items": [{
                    "id": "fix-solar",
                    "media": "tv",
                    "title": "Solar System (2024)",
                    "year": 2024,
                    "path": "/tv/Solar.System.2024.S01",
                    "warning": "Matched by title only. Check this is the right show.",
                    "selectable": False,
                }],
            }],
        }
        enriched = fixes.enrich_warnings(cfg, store, found)
        cands = enriched["groups"][0]["items"][0]["candidates"]
        assert cands[0]["tvdb_id"] == "200"
        assert cands[0]["title"] == "Solar System"
    finally:
        store.close()


def test_plex_section_has_file_empty_title_fallback(monkeypatch):
    import io
    import urllib.parse
    import urllib.request
    from headroom import plex

    class Resp(io.BytesIO):
        def __init__(self, body: bytes):
            super().__init__(body)
            self.headers = {"Content-Type": "text/xml"}
            self.status = 200

    seen_queries = []

    def movie_urlopen(req, timeout=None):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        seen_queries.append(q)
        if q.get("title"):
            return Resp(b'<MediaContainer size="0" viewGroup="movie"/>')
        return Resp(b'<MediaContainer size="1"><Video type="movie"><Media><Part file="/movies/HP/hp.mp4"/></Media></Video></MediaContainer>')

    monkeypatch.setattr(urllib.request, "urlopen", movie_urlopen)
    assert plex.section_has_file("http://plex.local", "tok", "1", "/movies/HP/hp.mp4", "Sorcerers Stone") is True
    assert any(not q for q in seen_queries)

    seen_queries.clear()

    def show_urlopen(req, timeout=None):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        seen_queries.append(q)
        if q.get("title"):
            return Resp(b'<MediaContainer size="0" viewGroup="show"/>')
        if q.get("type") == ["4"]:
            return Resp(b'<MediaContainer size="1"><Video type="episode"><Media><Part file="/tv/Show/ep.mkv"/></Media></Video></MediaContainer>')
        raise AssertionError(q)

    monkeypatch.setattr(urllib.request, "urlopen", show_urlopen)
    assert plex.section_has_file("http://plex.local", "tok", "2", "/tv/Show/ep.mkv", "UK Title") is True
    assert any(q.get("sort") == ["addedAt:desc"] for q in seen_queries)


def test_add_series_sets_existing_path_and_apply_tv_polls_rescan(tmp_path, monkeypatch):
    root = tmp_path / "TV"
    show_dir = root / "Cesar Millan - Better Human Better Dog"
    show_dir.mkdir(parents=True)
    added_bodies = []

    class FakeSonarr:
        def __init__(self, *a, **k):
            pass

        def lookup(self, term):
            return [{"title": "Cesar Millan: Better Human Better Dog", "tvdbId": 407488}]

        def series(self):
            return []

        def language_profiles(self):
            return [{"id": 1, "name": "English"}]

        def quality_profiles(self):
            return [{"id": 1, "name": "Any"}]

        def root_folders(self):
            return [{"path": str(root)}]

        def add_series(self, body):
            added_bodies.append(dict(body))
            return {"id": 631}

        def rescan(self, series_id):
            assert series_id == 631

        def episode_files(self, series_id):
            return [{"id": 1, "path": str(show_dir / "ep1.mkv")}]

    monkeypatch.setattr(fixes, "Sonarr", FakeSonarr)
    monkeypatch.setattr(fixes, "_scan_plex", lambda *a, **k: None)
    cfg = Config(sonarr_url="http://sonarr.local", sonarr_api_key="s")
    res = fixes.apply_fix(cfg, None, {
        "id": "fix-cm",
        "group": "not_in_radarr",
        "media": "tv",
        "title": "Cesar Millan: Better Human Better Dog",
        "tvdb_id": "407488",
        "folder": str(show_dir),
        "path": str(show_dir),
    })
    assert res["status"] == "Fixed"
    assert res["detail"] == "Sonarr has the files."
    assert added_bodies[0]["rootFolderPath"] == str(root)
    assert added_bodies[0]["path"] == str(show_dir)


def test_fixes_frontend_year_dedupe_checkbox_and_logout_poll_stop():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "headroom/static/preview/preview.js").read_text(encoding="utf-8")
    tpl = (root / "headroom/templates/preview/fixes.html").read_text(encoding="utf-8")
    assert "function formatTitleYear(title, year)" in js
    assert 'var rowMain = $(".item-row", row) || $(".item-head", row)' in js
    sign_out_idx = js.index('event.target.closest("[data-sign-out]")')
    sign_out_block = js[sign_out_idx:sign_out_idx + 700]
    assert "swapPollStopped = true;" in sign_out_block
    assert "clearTimeout(swapPollTimer);" in sign_out_block
    assert "swapPollStopped = false;" in sign_out_block
    assert "endswith('(' ~ " in tpl


def test_localdb_stale_metadata_deleted_at_with_live_media_part_is_not_plex_deleted(tmp_path):
    import sqlite3
    from headroom import localdb

    live_file = tmp_path / "The.Odyssey.2026.WEBRip.mkv"
    old_file = tmp_path / "The.Odyssey.2026.BluRay.mkv"
    deleted_file = tmp_path / "Gone.In.Plex.2024.mkv"
    live_file.write_bytes(b"live")
    deleted_file.write_bytes(b"gone")
    # Note: old_file does not exist on disk, matching Plex after file replacement.

    plex_db = tmp_path / "com.plexapp.plugins.library.db"
    conn = sqlite3.connect(plex_db)
    conn.executescript("""
        CREATE TABLE metadata_items (
            id INTEGER PRIMARY KEY, metadata_type INTEGER, parent_id INTEGER,
            title TEXT, year INTEGER, added_at INTEGER, guid TEXT, deleted_at INTEGER,
            library_section_id INTEGER
        );
        CREATE TABLE media_items (
            id INTEGER PRIMARY KEY, metadata_item_id INTEGER, deleted_at INTEGER, size INTEGER
        );
        CREATE TABLE media_parts (
            id INTEGER PRIMARY KEY, media_item_id INTEGER, file TEXT, size INTEGER, deleted_at INTEGER
        );
        INSERT INTO metadata_items VALUES
            (292690, 1, NULL, 'The Odyssey', 2026, 1700000000, 'plex://movie/odyssey', 1794988019, 1),
            (300001, 1, NULL, 'Gone In Plex', 2024, 1700000000, 'plex://movie/gone', 1794988019, 1);
        INSERT INTO media_items VALUES
            (316007, 292690, 1794988019, 22659311585),
            (316679, 292690, NULL, 22333075923),
            (400001, 300001, 1794988019, 1000);
    """)
    conn.execute("INSERT INTO media_parts VALUES (940059, 316007, ?, 22659311585, 1794988019)", (str(old_file),))
    conn.execute("INSERT INTO media_parts VALUES (940731, 316679, ?, 22333075923, NULL)", (str(live_file),))
    conn.execute("INSERT INTO media_parts VALUES (500001, 400001, ?, 1000, 1794988019)", (str(deleted_file),))
    conn.commit()
    conn.close()

    localdb.reset_file_cache()
    items = localdb.read_plex_items(str(plex_db))
    assert items["292690"]["plex_deleted"] is False
    assert items["292690"]["files"] == [str(live_file)]
    assert items["300001"]["plex_deleted"] is True
    assert items["300001"]["files"] == [str(deleted_file)]

    catalog = fixes.catalog_rows(items)
    found = fixes.detect({
        "radarr_movies.json": [],
        "plex_catalog.json": catalog,
        "plex_movies.json": [],
        "movie_copies.json": [],
        "_torrents": [],
    })
    mp = next(g["items"] for g in found["groups"] if g["key"] == "missing_plex")
    mp_paths = {it["path"] for it in mp}
    assert str(live_file) not in mp_paths
    assert str(deleted_file) in mp_paths




