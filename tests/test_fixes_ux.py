"""Regression tests for Library fixes UX, feedback, warning resolution, and Oversized watch history."""

from __future__ import annotations

import time

from headroom import fixes, plex
import textwrap
from headroom.app import create_app
from headroom.config import Config, load_config
from headroom.monitor import Monitor
from headroom.storage import Store


def _fixture_client(tmp_path):
    fixes.reset_fixture_state()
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
    page = client.get("/headroom/fixes").data.decode("utf-8")
    # Extract CSRF token from body data-csrf
    marker = 'data-csrf="'
    idx = page.index(marker) + len(marker)
    csrf = page[idx:page.index('"', idx)]
    headers = {"X-CSRF-Token": csrf, "X-Headroom": "1"}
    return app, client, headers


def test_tab_labels_explanations_and_subtitle(tmp_path):
    _app, client, _headers = _fixture_client(tmp_path)
    html = client.get("/headroom/fixes").data.decode("utf-8")
    assert "Missing in Plex" in html
    assert "Not imported" in html
    assert "Not in Radarr/Sonarr" in html
    assert "Untracked files" not in html
    assert "Not managed" not in html
    assert "Files where Plex, Radarr, and Sonarr are out of sync." in html
    assert "Fix rescans Plex." in html
    assert "Fix imports it into Radarr or Sonarr." in html
    assert "Fix adds it without searching and imports the existing file." in html


def test_decorate_overrides_stale_snapshot_tab_labels(tmp_path):
    stale = {
        "count": 1,
        "fixable": 1,
        "bytes": 100,
        "groups": [{
            "key": "missing_radarr",
            "label": "Untracked files",
            "help": "Old help text",
            "count": 1,
            "bytes": 100,
            "items": [{
                "id": "fix-1", "group": "missing_radarr", "title": "Lomu", "year": 2026,
                "path": "/movies/lomu.mkv", "bytes": 100, "selectable": True, "warning": "",
            }],
        }],
    }
    out = fixes.apply_user_state(stale, set(), {}, {})
    assert out["groups"][0]["label"] == "Not imported"
    assert "Fix imports it into Radarr or Sonarr." in out["groups"][0]["help"]


def test_plex_rescan_polls_and_reports_fixed_or_pending(tmp_path, monkeypatch):
    movie = tmp_path / "Predator.Badlands.2025.mkv"
    movie.write_bytes(b"0" * 16)
    cfg = Config(
        data_dir=str(tmp_path),
        plex_server_url="http://plex.local:32400",
        plex_token="tok",
    )
    monkeypatch.setattr(fixes, "PLEX_SCAN_WAIT_SECONDS", 0.15)
    monkeypatch.setattr(fixes, "PLEX_SCAN_POLL_SECONDS", 0.02)
    monkeypatch.setattr(plex, "refresh_section", lambda *a, **kw: None)

    calls = {"n": 0}
    def found_on_second(*a, **kw):
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(plex, "section_has_file", found_on_second)
    item = {
        "id": "fix-missing_plex-1", "group": "missing_plex", "title": "Predator: Badlands",
        "path": str(movie), "section_id": "1", "media": "movie",
    }
    res = fixes.apply_fix(cfg, None, item)
    assert res["status"] == "Fixed"
    assert calls["n"] >= 2

    # When Plex does not find it within the bounded window -> pending message
    monkeypatch.setattr(plex, "section_has_file", lambda *a, **kw: False)
    res2 = fixes.apply_fix(cfg, None, item)
    assert res2["status"] == "Needs attention"
    assert res2.get("pending") is True
    assert "Plex is rescanning" in res2["detail"]


def test_resolved_items_hidden_until_next_sync(tmp_path):
    store = Store(str(tmp_path / "headroom.db"))
    store.mark_fix_resolved("fix-1", synced_at=1000)
    found = {
        "count": 1, "fixable": 1, "bytes": 500,
        "groups": [{
            "key": "missing_plex", "label": "Missing in Plex", "help": "",
            "count": 1, "bytes": 500,
            "items": [{"id": "fix-1", "group": "missing_plex", "title": "Test", "bytes": 500, "selectable": True, "warning": ""}],
        }],
    }
    # Before next sync (synced_at == 1000): item is filtered out
    res_map = store.fix_resolved()
    resolved_now = {k for k, v in res_map.items() if v >= 1000}
    before = fixes.apply_user_state(found, resolved_now, {}, {})
    assert before["count"] == 0
    assert before["fixable"] == 0

    # After next sync (synced_at == 2000): item re-verified and shown if still detected
    resolved_after = {k for k, v in res_map.items() if v >= 2000}
    after = fixes.apply_user_state(found, resolved_after, {}, {})
    assert after["count"] == 1
    assert after["fixable"] == 1


def test_fix_job_marks_resolved_and_updates_fixable_count(tmp_path):
    _app, client, headers = _fixture_client(tmp_path)
    st0 = client.get("/headroom/api/fixes/status").get_json()
    initial_fixable = st0["fixable"]
    r = client.post("/headroom/api/fixes/run", headers=headers, json={"ids": ["fix-odyssey"], "group": "missing_plex"})
    assert r.status_code == 200
    for _ in range(40):
        st = client.get("/headroom/api/fixes/status").get_json()
        if not st["job"].get("running"):
            break
        time.sleep(0.05)
    assert st["job"]["results"][-1]["status"] == "Fixed"
    assert st["fixable"] == initial_fixable - 1
    # Reloading /fixes should not show fix-odyssey
    html = client.get("/headroom/fixes").data.decode("utf-8")
    assert 'data-id="fix-odyssey"' not in html


def test_clean_lookup_term_and_enrich_warnings(tmp_path, monkeypatch):
    title, yr = fixes.clean_lookup_term(
        "Star.Wars.Episode.III.Revenge.of.the.Sith.2005.720p.BluRay.DTS-ES.x264-DON",
        0,
        "/Movies/Star.Wars.Episode.III.Revenge.of.the.Sith.2005.720p.BluRay.DTS-ES.x264-DON.mkv",
    )
    assert yr == 2005
    assert "Revenge of the Sith" in title
    assert "720p" not in title

    def fake_lookup(cfg, item, query="", fixture=False):
        t = item.get("title") or ""
        if "Logan" in t:
            return {
                "query": "Logan 2017", "media": "movie",
                "candidates": [{"tmdb_id": "263115", "title": "Logan", "year": 2017, "poster": "", "overview": ""}],
                "confident": {"tmdb_id": "263115", "title": "Logan", "year": 2017, "poster": "", "overview": ""},
            }
        if "Return" in t:
            return {
                "query": "The Return 2024", "media": "movie",
                "candidates": [
                    {"tmdb_id": "101", "title": "The Return", "year": 2024, "poster": "", "overview": ""},
                    {"tmdb_id": "102", "title": "The Return", "year": 2024, "poster": "", "overview": ""},
                ],
                "confident": None,
            }
        if "Cesar" in t:
            return {
                "query": "Cesar Millan", "media": "tv",
                "candidates": [{"tvdb_id": "406512", "title": "Cesar Millan: Better Human Better Dog", "year": 2021, "network": "Nat Geo", "poster": ""}],
                "confident": None,
            }
        return {"query": t, "media": "movie", "candidates": [], "confident": None}

    monkeypatch.setattr(fixes, "lookup_candidates", fake_lookup)
    store = Store(str(tmp_path / "headroom.db"))
    cfg = Config(data_dir=str(tmp_path))
    found = {
        "count": 4, "fixable": 0, "bytes": 400,
        "groups": [{
            "key": "not_in_radarr", "label": "Not in Radarr/Sonarr", "help": "",
            "count": 4, "bytes": 400,
            "items": [
                {"id": "m1", "group": "not_in_radarr", "title": "Logan", "year": 2017, "media": "movie", "bytes": 100, "warning": "Plex has no TMDb id for this film, so Radarr cannot add it safely.", "ambiguous": True, "selectable": False},
                {"id": "m2", "group": "not_in_radarr", "title": "The Return", "year": 2024, "media": "movie", "bytes": 100, "warning": "Plex has no TMDb id for this film, so Radarr cannot add it safely.", "ambiguous": True, "selectable": False},
                {"id": "m3", "group": "not_in_radarr", "title": "ROTS Ultimate Edition U KifoPL", "year": 0, "media": "movie", "bytes": 100, "warning": "Plex has no TMDb id for this film, so Radarr cannot add it safely.", "ambiguous": True, "selectable": False},
                {"id": "s1", "group": "not_in_radarr", "title": "Cesar Millan: Better Human Better Dog", "year": 2021, "media": "tv", "bytes": 100, "warning": "Matched by title only. Check this is the right show.", "ambiguous": True, "selectable": False},
            ],
        }],
    }
    enriched = fixes.enrich_warnings(cfg, store, found)
    by_id = {it["id"]: it for it in enriched["groups"][0]["items"]}
    assert by_id["m1"]["tmdb_id"] == "263115"
    assert by_id["m1"]["selectable"] is True
    assert by_id["m1"]["warning"] == ""
    assert by_id["m2"]["warning_kind"] == "choose_movie"
    assert len(by_id["m2"]["candidates"]) == 2
    assert by_id["m3"]["needs_decision"] is True
    assert by_id["m3"]["warning_kind"] == "no_match"
    assert by_id["s1"]["warning_kind"] == "confirm_show"
    assert by_id["s1"]["candidates"][0]["tvdb_id"] == "406512"


def test_match_and_ignore_endpoints(tmp_path):
    _app, client, headers = _fixture_client(tmp_path)
    # Candidates endpoint works for choose_movie
    c = client.get("/headroom/api/fixes/candidates?id=fix-ambiguous")
    assert c.status_code == 200
    assert len(c.get_json()["candidates"]) >= 2

    # Save chosen match -> becomes fixable
    m = client.post("/headroom/api/fixes/match", headers=headers, json={
        "id": "fix-ambiguous", "tmdb_id": "1043905", "title": "The Return", "year": 2024,
    })
    assert m.status_code == 200
    assert m.get_json()["ok"] is True

    # Keep/ignore fan-edit -> removed from /fixes, appears in unified /reclaim/kept
    ig = client.post("/headroom/api/fixes/ignore", headers=headers, json={"id": "fix-fanedit", "ignored": True})
    assert ig.status_code == 200
    html = client.get("/headroom/fixes").data.decode("utf-8")
    assert 'data-id="fix-fanedit"' not in html
    kept_html = client.get("/headroom/reclaim/kept").data.decode("utf-8")
    assert 'data-id="fix-fanedit"' in kept_html

    # Unkeep via /api/unkeep -> restored to /fixes and removed from /reclaim/kept
    unig = client.post("/headroom/api/unkeep", headers=headers, json={"id": "fix-fanedit"})
    assert unig.status_code == 200
    html2 = client.get("/headroom/fixes").data.decode("utf-8")
    assert 'data-id="fix-fanedit"' in html2
    kept_html2 = client.get("/headroom/reclaim/kept").data.decode("utf-8")
    assert 'data-id="fix-fanedit"' not in kept_html2


def test_oversized_history_loads_and_js_calls_loadItemHistory(tmp_path):
    _app, client, _headers = _fixture_client(tmp_path)
    page = client.get("/headroom/oversized").data.decode("utf-8")
    assert "data-item-history" in page
    # Check JS calls loadItemHistory in the non-data-detail-url branch
    js = client.get("/headroom/static/preview/preview.js").data.decode("utf-8")
    assert "} else if (!open) {\n          loadItemHistory(detail);" in js
    # Check API returns 200 for oversized items
    import re
    ids = re.findall(r'data-item-history data-id="([^"]+)"', page)
    assert ids, "Expected at least one oversized item"
    for item_id in ids[:3]:
        resp = client.get(f"/headroom/api/library/item-history?id={item_id}")
        assert resp.status_code == 200, (item_id, resp.data)
        assert "watchers" in resp.get_json()
