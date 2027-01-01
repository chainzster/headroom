"""Regressions from the live Reclaim and Library fixes round."""

import textwrap
from pathlib import Path

from headroom import fixes
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store


def _client(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        base_url = headroom/
        [library]
        source = fixture
        [storage]
        data_dir = %s
    """ % (tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    return app.test_client(), cfg


def _csrf(client):
    page = client.get("/headroom/reclaim")
    assert page.status_code == 200
    marker = 'data-csrf="'
    html = page.data.decode("utf-8")
    start = html.index(marker) + len(marker)
    return html[start:html.index('"', start)]


def test_keep_click_is_not_swallowed_by_the_tooltip():
    source = (Path(__file__).resolve().parents[1] / "headroom" / "static" / "preview" / "preview.js").read_text(encoding="utf-8")
    assert 'button[data-keep]' in source
    assert "function hasOwnAction" in source
    assert 'node.matches("a, button[data-keep], button[data-unkeep], button[data-refresh]")' in source


def test_keep_persists_and_marks_the_row(tmp_path):
    client, cfg = _client(tmp_path)
    token = _csrf(client)
    resp = client.post(
        "/headroom/api/keep",
        json={"id": "movie-103", "kept": True},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 200
    assert "movie-103" in resp.get_json()["kept"]
    saved = Path(cfg.data_dir, "keeps.json")
    assert "movie-103" in saved.read_text(encoding="utf-8")
    page = client.get("/headroom/reclaim").data.decode("utf-8")
    assert 'data-id="movie-103"' in page
    assert 'aria-pressed="true"' in page
    assert "shield-on" in page
    assert 'fill="currentColor"' in page


def test_season_and_movie_of_similar_size_score_alike():
    entries = {row["id"]: row for row in model.build_library()["entries"]}
    season = None
    for show in entries.values():
        if show["kind"] != "show":
            continue
        for row in show.get("seasons") or []:
            if row.get("index") and not row.get("_favourite") and row["bytes"] > 5 * model.GiB:
                season = row
                break
        if season:
            break
    assert season
    movie_index = model.reclaim_index(season["bytes"], season["months_idle"], False)
    # Season scoring uses the same formula. A favourite season is the only half.
    assert season["index"] in (movie_index, movie_index // 2, int(round(movie_index / 2)))
    show = next(row for row in entries.values() if row["kind"] == "show" and row.get("status") == "ranked"
                and len([s for s in row["seasons"] if s.get("index") is not None]) > 1)
    ranked = [s["index"] for s in show["seasons"] if s.get("index") is not None]
    assert show["index"] == sum(ranked)
    assert show["index"] > max(ranked)


def test_reclaim_ranks_each_past_season_beside_movies(tmp_path):
    client, _cfg = _client(tmp_path)
    page = client.get("/headroom/reclaim").data.decode("utf-8")
    assert "Each past season is ranked on its own" in page
    entries = model.build_library()["entries"]
    seasons = model.season_list(entries)
    ranked_seasons = [row for row in seasons if row.get("status") == "ranked"]
    assert ranked_seasons
    top = ranked_seasons[0]
    assert top["title"] in page
    assert 'data-id="%s"' % top["id"] in page
    # A multi-season show is not one ranked row. Its seasons are.
    show = next(row for row in entries if row["kind"] == "show" and row.get("status") == "ranked"
                and len([s for s in row["seasons"] if s.get("index") is not None]) > 1)
    assert show["index"] > max(s["index"] for s in show["seasons"] if s.get("index") is not None)
    detail = client.get("/headroom/api/library/item-detail?id=" + top["id"])
    assert detail.status_code == 200
    assert "Watch history" in detail.data.decode("utf-8")


def test_fix_ids_stay_unique_when_two_tabs_share_a_path(tmp_path):
    path = tmp_path / "TV" / "South Park" / "Season 27" / "ep.mkv"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * 40)
    payloads = {
        "radarr_movies.json": [],
        "plex_catalog.json": [],
        "plex_movies.json": [],
        "movie_copies.json": [],
        "sonarr_series.json": [{"id": 4, "title": "South Park", "year": 1997, "path": str(tmp_path / "TV" / "South Park")}],
        "sonarr_files.json": [],
        "tv_files.json": {
            "roots": [str(tmp_path / "TV")],
            "files": [{"path": str(path), "folder": str(tmp_path / "TV" / "South Park"),
                       "season": 27, "episode": 6, "bytes": 40}],
            "shows": [{"folder": str(tmp_path / "TV" / "South Park"), "title": "South Park",
                       "year": 1997, "series_id": 4, "rating_key": "77", "managed": True,
                       "files": [{"path": str(path), "bytes": 40, "season": 27, "episode": 6}]}],
            "plex_paths": [],
            "duplicates": [],
        },
        "_torrents": [],
    }
    found = fixes.detect(payloads)
    ids = [item["id"] for group in found["groups"] for item in group["items"]]
    assert ids
    assert len(ids) == len(set(ids))
    assert all(item_id.startswith("fix-missing_radarr-") or item_id.startswith("fix-missing_plex-")
               or item_id.startswith("fix-not_in_radarr-") for item_id in ids)
    # The same path listed under two groups must not reuse one id.
    left = fixes._row("missing_plex", str(path), 40, "South Park", 1997, "p", "Scan.", [])
    right = fixes._row("missing_radarr", str(path), 40, "South Park", 1997, "p", "Import.", [])
    assert left["id"] != right["id"]


def test_fix_plan_lists_only_the_selected_tab_item(tmp_path):
    client, _cfg = _client(tmp_path)
    token = _csrf(client)
    page = client.get("/headroom/fixes").data.decode("utf-8")
    assert "fix-odyssey" in page
    resp = client.post(
        "/headroom/api/fixes/plan",
        json={"ids": ["fix-odyssey"], "group": "missing_plex"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["count"] == 1
    assert body["actions"] == ["The Odyssey: Scan Movies in Plex."]
    # The same id from another tab must not pull extra rows into this confirm.
    leaked = client.post(
        "/headroom/api/fixes/plan",
        json={"ids": ["fix-odyssey", "fix-plex-only"], "group": "missing_plex"},
        headers={"X-CSRF-Token": token},
    )
    assert leaked.get_json()["count"] == 1


def test_each_fix_tab_can_start_a_job(tmp_path):
    client, _cfg = _client(tmp_path)
    token = _csrf(client)
    chosen = {
        "missing_plex": "fix-odyssey",
        "missing_radarr": "fix-me-before",
        "not_in_radarr": "fix-plex-only",
    }
    for group, item_id in chosen.items():
        planned = client.post(
            "/headroom/api/fixes/plan",
            json={"ids": [item_id], "group": group},
            headers={"X-CSRF-Token": token},
        )
        assert planned.status_code == 200, group
        assert planned.get_json()["count"] == 1
        started = client.post(
            "/headroom/api/fixes/run",
            json={"ids": [item_id], "group": group},
            headers={"X-CSRF-Token": token},
        )
        assert started.status_code == 200, started.get_json()
    status = client.get("/headroom/api/fixes/status").get_json()
    assert status["job"]["total"] >= 1


def test_missing_plex_poster_does_not_404(tmp_path):
    client, _cfg = _client(tmp_path)
    page = client.get("/headroom/fixes").data.decode("utf-8")
    assert "/art/plex-" not in page
    gone = client.get("/headroom/art/plex-424242")
    assert gone.status_code == 200
    assert gone.mimetype == "image/svg+xml"


def test_four_k_page_is_gone_and_large_versions_redirects(tmp_path):
    client, _cfg = _client(tmp_path)
    reclaim = client.get("/headroom/reclaim").data.decode("utf-8")
    assert ">4K<" not in reclaim
    assert "Large versions" not in reclaim
    assert client.get("/headroom/reclaim/4k").status_code == 404
    redirected = client.get("/headroom/reclaim/large")
    assert redirected.status_code == 302
    assert redirected.headers["Location"].endswith("/headroom/reclaim/oversized")


def test_manifest_icons_are_opaque_and_sized(tmp_path):
    client, _cfg = _client(tmp_path)
    manifest = client.get("/headroom/manifest.webmanifest").get_json()
    sizes = {(icon["sizes"], icon["purpose"]) for icon in manifest["icons"]}
    assert ("180x180", "any") in sizes
    assert ("192x192", "any") in sizes
    assert ("512x512", "any") in sizes
    assert ("512x512", "maskable") in sizes
    icon = client.get("/headroom/static/preview/icons/apple-touch-icon.png")
    assert icon.status_code == 200
    assert icon.data[:8] == b"\x89PNG\r\n\x1a\n"


def test_fixture_duplicate_plan_names_the_copy_that_stays(tmp_path):
    from werkzeug.security import generate_password_hash
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        base_url = headroom/
        [auth]
        username = me
        password_hash = %s
        [library]
        source = fixture
        [storage]
        data_dir = %s
    """ % (generate_password_hash("pw"), tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    client = create_app(cfg, store, Monitor(cfg, store)).test_client()
    client.get("/headroom/reclaim/duplicates", headers={"Authorization": "Basic bWU6cHc="})
    # The test client keeps the session from the page request above only when auth succeeds.
    page = client.get("/headroom/reclaim/duplicates", headers={"Authorization": "Basic bWU6cHc="})
    html = page.data.decode("utf-8")
    token = html.split('data-csrf="', 1)[1].split('"', 1)[0]
    resp = client.post(
        "/headroom/api/remove/plan",
        json={"items": [{"id": "tvcopy-lantern-s01e02"}]},
        headers={"Authorization": "Basic bWU6cHc=", "X-CSRF-Token": token},
    )
    assert resp.status_code == 200, resp.get_json()
    item = resp.get_json()["items"][0]
    assert item["kept_label"] == "The.Lantern.District.S01E02.2160p.mkv"


def test_incomplete_and_duplicates_pages_offer_a_delete_dock(tmp_path):
    client, _cfg = _client(tmp_path)
    incomplete = client.get("/headroom/reclaim/incomplete").data.decode("utf-8")
    duplicates = client.get("/headroom/reclaim/duplicates").data.decode("utf-8")
    assert "data-partial-dock" in incomplete
    assert "data-duplicate-dock" in duplicates
    assert "Keep " in duplicates
