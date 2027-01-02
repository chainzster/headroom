"""Tests for unified Kept/Ignored across Reclaim & Fixes, swap push notification controls, and 55s manual search timeout."""

from __future__ import annotations

import re
import time

import pytest

from headroom import alerts, library, replace
from headroom.app import create_app
from headroom.config import Config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store


G = 1024 ** 3


@pytest.fixture(autouse=True)
def _reset_model_runtime():
    yield
    model.set_live(False)
    model.clear_runtime()


def _make_live_app(tmp_path, monkeypatch):
    cfg = Config(
        base_url="/headroom",
        data_dir=str(tmp_path),
        tautulli_url="http://t",
        tautulli_api_key="t",
        sonarr_url="http://s",
        sonarr_api_key="s",
        radarr_url="http://r",
        radarr_api_key="r",
    )
    store = Store(tmp_path / "headroom.db")
    now = int(time.time())
    view = {
        "now": now,
        "quota_raw": {
            "used": 500 * G, "total": 1000 * G, "free": 500 * G, "percent": 50.0,
            "change_24h": None, "change_7d": None, "ts": now,
        },
        "percent_raw": 50.0,
        "entries": [
            {"id": "movie-1", "kind": "movie", "title": "Big Film", "bytes": 12 * G,
             "quality": "1080p", "_runtime_min": 110, "status": "ranked", "kept": False},
            {"id": "movie-2", "kind": "movie", "title": "Old Codec Film", "bytes": 8 * G,
             "quality": "1080p", "_runtime_min": 100, "status": "ranked", "kept": False},
        ],
        "oversized": [
            {"id": "movie-1", "kind": "movie", "title": "Big Film", "bytes": 12 * G,
             "typical_bytes": 4 * G, "savings_bytes": 8 * G, "ratio": 3.0,
             "quality": "1080p", "resolution": "1080p", "codec": "HEVC", "links_src": {}},
        ],
        "summary": {
            "suggested_bytes": 0, "suggested_count": 0, "never_bytes": 0, "never_count": 0,
            "oversized_bytes": 8 * G, "oversized_count": 1, "categories": [], "junk_bytes": 0,
        },
        "tree": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
        "chart": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
        "report": {"leftovers": {"enabled": False, "error": None, "items": [], "torrents": 0},
                   "junk": [], "files": [], "duplicates": []},
        "scan": {"ts": now, "total": 0},
        "look": {
            "h264": {
                "count": 1, "bytes": 8 * G, "saving_bytes": 4 * G,
                "items": [
                    {"id": "movie-2", "kind": "movie", "title": "Old Codec Film",
                     "bytes": 8 * G, "saving_bytes": 4 * G, "quality": "1080p",
                     "codec": "H.264", "links_src": {}},
                ],
            },
            "uhd": {"count": 0, "bytes": 0, "items": []},
            "duplicates": {
                "count": 1, "bytes": 5 * G,
                "items": [
                    {"id": "copy-99", "title": "Dup Movie", "media": "movie",
                     "path": "/media/Movies/Dup (2020)/dup.mkv", "bytes": 5 * G,
                     "kept_label": "1080p"},
                ],
            },
            "incomplete": {
                "count": 1, "bytes": 2 * G,
                "items": [
                    {"id": "partial-77", "name": "unfinished.mkv.part",
                     "path": "/downloads/unfinished.mkv.part", "bytes": 2 * G},
                ],
            },
            "music": {
                "count": 12, "bytes": 1 * G,
                "items": [
                    {"name": "Daft Punk", "bytes": 1 * G, "files": 12, "albums": []},
                ],
            },
        },
        "library_fixes": {"count": 0, "fixable": 0, "bytes": 0, "groups": []},
        "category_events": [],
        "watch_version": model.WATCH_VERSION,
    }
    monkeypatch.setattr(
        library, "activate",
        lambda c, s=None: (model.set_live(True), model.use_runtime(None, now, view), "live")[2],
    )
    monkeypatch.setattr(library, "maybe_ui_refresh", lambda c, s=None: None)
    monkeypatch.setattr(library, "start_warm", lambda *a, **k: None)
    mon = Monitor(cfg, store)
    app = create_app(cfg, store, mon)
    return app, cfg, store


def _csrf(client):
    html = client.get("/headroom/settings").data.decode("utf-8")
    m = re.search(r'data-csrf="([^"]+)"', html) or re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "CSRF token missing"
    return {"X-CSRF-Token": m.group(1)}


def test_unified_kept_across_all_reclaim_pages(tmp_path, monkeypatch):
    app, cfg, store = _make_live_app(tmp_path, monkeypatch)
    client = app.test_client()
    try:
        headers = _csrf(client)

        # Every Reclaim page renders the standard Keep shield button and no Ignored tab
        over_html = client.get("/headroom/reclaim/oversized").data.decode("utf-8")
        older_html = client.get("/headroom/reclaim/older").data.decode("utf-8")
        dups_html = client.get("/headroom/reclaim/duplicates").data.decode("utf-8")
        inc_html = client.get("/headroom/reclaim/incomplete").data.decode("utf-8")
        music_html = client.get("/headroom/reclaim/music").data.decode("utf-8")

        assert 'data-keep-direct' in over_html and 'aria-label="Keep Big Film"' in over_html
        assert 'data-swap-panel="ignored"' not in over_html
        assert 'data-keep-direct' in older_html and 'aria-label="Keep Old Codec Film"' in older_html
        assert 'data-swap-panel="ignored"' not in older_html
        assert 'data-keep-direct' in dups_html and 'aria-label="Keep Dup Movie"' in dups_html
        assert 'data-keep-direct' in inc_html and 'aria-label="Keep unfinished.mkv.part"' in inc_html
        assert 'data-keep-direct' in music_html and 'aria-label="Keep Daft Punk"' in music_html

        m_music_id = re.search(r'data-id="(music-[a-f0-9]+)"', music_html)
        assert m_music_id, "Music row should get a deterministic ID"
        music_id = m_music_id.group(1)

        # Keep one item from each Reclaim page via /api/keep
        to_keep = [
            {"id": "movie-1", "kept": True, "title": "Big Film", "kind": "movie", "bytes": 12 * G},
            {"id": "movie-2", "kept": True, "title": "Old Codec Film", "kind": "movie", "bytes": 8 * G},
            {"id": "copy-99", "kept": True, "title": "Dup Movie", "kind": "duplicate", "bytes": 5 * G},
            {"id": "partial-77", "kept": True, "title": "unfinished.mkv.part", "kind": "incomplete", "bytes": 2 * G},
            {"id": music_id, "kept": True, "title": "Daft Punk", "kind": "music", "bytes": 1 * G},
        ]
        for payload in to_keep:
            r = client.post("/headroom/api/keep", json=payload, headers=headers)
            assert r.status_code == 200 and r.get_json()["ok"] is True

        # Every item is now hidden from its respective Reclaim list
        assert "Big Film" not in client.get("/headroom/reclaim/oversized").data.decode("utf-8")
        assert "Old Codec Film" not in client.get("/headroom/reclaim/older").data.decode("utf-8")
        assert "Dup Movie" not in client.get("/headroom/reclaim/duplicates").data.decode("utf-8")
        assert "unfinished.mkv.part" not in client.get("/headroom/reclaim/incomplete").data.decode("utf-8")
        assert "Daft Punk" not in client.get("/headroom/reclaim/music").data.decode("utf-8")

        # All 5 appear together in the single unified /reclaim/kept page
        kept_html = client.get("/headroom/reclaim/kept").data.decode("utf-8")
        for label in ("Big Film", "Old Codec Film", "Dup Movie", "unfinished.mkv.part", "Daft Punk"):
            assert label in kept_html
        assert "Duplicate" in kept_html
        assert "Incomplete" in kept_html
        assert "Music" in kept_html

        # Unkeeping them in bulk restores every item to its list
        r_un = client.post(
            "/headroom/api/unkeep",
            json={"ids": [p["id"] for p in to_keep]},
            headers=headers,
        )
        assert r_un.status_code == 200
        assert "Big Film" in client.get("/headroom/reclaim/oversized").data.decode("utf-8")
        assert "Old Codec Film" in client.get("/headroom/reclaim/older").data.decode("utf-8")
        assert "Dup Movie" in client.get("/headroom/reclaim/duplicates").data.decode("utf-8")
        assert "unfinished.mkv.part" in client.get("/headroom/reclaim/incomplete").data.decode("utf-8")
        assert "Daft Punk" in client.get("/headroom/reclaim/music").data.decode("utf-8")
        assert "Nothing kept" in client.get("/headroom/reclaim/kept").data.decode("utf-8")
    finally:
        store.close()


def test_swap_push_notification_settings_and_gating(tmp_path, monkeypatch):
    app, cfg, store = _make_live_app(tmp_path, monkeypatch)
    client = app.test_client()
    try:
        # Defaults include all 3 swap notification types
        prefs = alerts.prefs_for(cfg, store)
        assert prefs["swap_complete"] is True
        assert prefs["swap_failed"] is True
        assert prefs["swap_skipped"] is True

        # Settings page renders checkboxes for all 3 swap notification controls
        settings_html = client.get("/headroom/settings").data.decode("utf-8")
        assert 'name="swap_complete"' in settings_html
        assert 'name="swap_failed"' in settings_html
        assert 'name="swap_skipped"' in settings_html

        headers = _csrf(client)
        # Toggle swap_skipped off and swap_failed off via API
        r = client.post(
            "/headroom/api/push/prefs",
            json={"swap_complete": True, "swap_failed": False, "swap_skipped": False},
            headers=headers,
        )
        assert r.status_code == 200
        saved = r.get_json()["prefs"]
        assert saved["swap_complete"] is True
        assert saved["swap_failed"] is False
        assert saved["swap_skipped"] is False

        # replace._notify respects these prefs
        delivered = []
        monkeypatch.setattr(replace.push, "deliver", lambda c, s, payload: delivered.append(payload))
        replace._notify(cfg, store, "Swapped Film · saved 4 GB", "movie-1", title="Swap complete")
        replace._notify(cfg, store, "Film · download failed", "movie-2", title="Swap failed")
        replace._notify(cfg, store, "Film · No smaller release", "movie-3", title="Swap skipped")
        assert len(delivered) == 1
        assert delivered[0]["title"] == "Swap complete"
        assert delivered[0]["kind"] == "swap_complete"

        # Settings POST form also persists swap_skipped toggle
        csrf_val = headers["X-CSRF-Token"]
        r_form = client.post(
            "/headroom/settings",
            data={
                "csrf": csrf_val,
                "notify_prefs": "1",
                "swap_complete": "on",
                "swap_failed": "on",
                "swap_skipped": "on",
            },
            follow_redirects=False,
        )
        assert r_form.status_code == 200
        after_form = alerts.prefs_for(cfg, store)
        assert after_form["swap_complete"] is True
        assert after_form["swap_failed"] is True
        assert after_form["swap_skipped"] is True

        delivered.clear()
        replace._notify(cfg, store, "Film · No smaller release", "movie-3", title="Swap skipped")
        assert len(delivered) == 1
        assert delivered[0]["kind"] == "swap_skipped"
    finally:
        store.close()


def test_manual_search_enforces_55s_timeout(tmp_path, monkeypatch):
    app, cfg, store = _make_live_app(tmp_path, monkeypatch)
    try:
        assert replace.MANUAL_SEARCH_TIMEOUT == 55
        seen_timeouts = []

        class FakeRadarr:
            def __init__(self, url, key, timeout=30):
                self.timeout = timeout
                seen_timeouts.append(timeout)

            def releases(self, movie_id):
                return []

            def movie(self, movie_id):
                return {"id": movie_id, "isAvailable": True, "status": "released"}

        monkeypatch.setattr(replace, "Radarr", FakeRadarr)
        monkeypatch.setattr(replace.library, "source_of", lambda c: "live")
        with app.app_context():
            library.activate(cfg, store)
            res = replace.search(cfg, "movie-1", efficient=False, swap=True, manual=True)
        assert res["id"] == "movie-1"
        assert seen_timeouts and seen_timeouts[0] <= 55

        # Expired deadline raises ReplaceError(504) cleanly
        tok = replace._SEARCH_DEADLINE.set(time.monotonic() - 1.0)
        try:
            with pytest.raises(replace.ReplaceError) as exc_info:
                replace._remaining_search_timeout(180, "Sonarr")
            assert exc_info.value.status == 504
            assert "55s" in str(exc_info.value)
        finally:
            replace._SEARCH_DEADLINE.reset(tok)
    finally:
        store.close()
