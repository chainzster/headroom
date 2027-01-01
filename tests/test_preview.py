import json
import stat
import textwrap
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from headroom.app import create_app
from headroom.config import ConfigError, load_config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store

FAKE_QUOTA = """#!/bin/sh
cat <<'OUT'
Disk quotas for user test (uid 1000):
     Filesystem   space   quota   limit   grace   files   quota   limit   grace
      /dev/sda1    850G   1000G   1000G            10       0       0
OUT
"""

CAST = {"Nora", "Theo", "Priya", "Sam", "Wren", "Alexandria Montgomery-Whitfield"}
FIXTURES = Path(model.FIXTURES_DIR)
TEMPLATES = Path(__file__).resolve().parents[1] / "headroom" / "templates" / "preview"
PAGES = ("/headroom/", "/headroom/reclaim",
         "/headroom/oversized", "/headroom/storage")
UNUSED_ENTRY_FIELDS = (
    "why", "summary", "badges", "score", "unlikelihood", "seeding", "rating", "viewers",
)


@pytest.fixture
def env(tmp_path):
    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        port = 12345
        base_url = headroom/
        [monitor]
        quota_command = %s
        [directories]
        path = %s
        [storage]
        data_dir = %s
    """ % (script, tmp_path, tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    mon = Monitor(cfg, store)
    return cfg, store, mon, conf


def _client(env):
    cfg, store, mon, _conf = env
    return create_app(cfg, store, mon).test_client()


def _templates_ready():
    needed = ("overview.html", "reclaim.html", "oversized.html", "storage.html",
              "poster.svg")
    return all((TEMPLATES / name).is_file() for name in needed)


def _entries():
    return {e["id"]: e for e in model.build_library()["entries"]}


def test_existing_dashboard_still_works(env):
    client = _client(env)
    assert b"Headroom" in client.get("/headroom/").data


def test_overview_side_column_links_to_reclaim(env):
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    client = _client(env)
    body = client.get("/headroom/").data.decode("utf-8")
    assert "Whole list" not in body
    side = body.split('class="overview-side"', 1)[1]
    assert 'href="/headroom/reclaim"' in side
    assert ">Reclaim</a>" in side
    assert side.index("Next to go") < side.index("Also worth a look")
    main = body.split('class="overview-main"', 1)[1].split('class="overview-side"', 1)[0]
    assert "Also worth a look" not in main
    assert "Where it goes" in main
    assert "Over time" in main
    assert "Colour by" not in body
    assert "Standalone" not in body
    assert "Incomplete downloads" in side
    assert "Older format" in side
    assert "Music" in side
    assert ">4K<" not in side
    assert "Large versions" not in side


def test_preview_pages_render(env):
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    client = _client(env)
    for path in PAGES:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert b"Headroom" in resp.data


def test_preview_state_variants(env):
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    client = _client(env)
    for state in ("ready", "loading", "empty", "error", "nope"):
        resp = client.get("/headroom/?state=" + state)
        assert resp.status_code == 200
        body = resp.data.decode("utf-8")
        expected = "ready" if state == "nope" else state
        assert 'data-state="%s"' % expected in body


def test_preview_auth_applies(env):
    cfg, store, mon, _conf = env
    cfg.username, cfg.password_hash = "me", generate_password_hash("pw")
    client = create_app(cfg, store, mon).test_client()
    root = client.get("/")
    assert root.status_code == 302
    assert root.headers["Location"].endswith("/login")
    assert client.get("/api/library/history").status_code == 401
    assert client.get("/api/plan?target_gb=300").status_code == 401
    assert client.get("/art/movie-101").status_code == 401
    ok = client.get("/", headers={"Authorization": "Basic bWU6cHc="})
    if _templates_ready():
        assert ok.status_code == 200
    else:
        assert ok.status_code in (200, 500)


def test_preview_api_shapes(env):
    client = _client(env)
    dirs = client.get("/headroom/api/library/directories").get_json()
    assert set(dirs) >= {"scan", "enabled", "scanning", "error", "interval"}
    listing = dirs["scan"]["listing"]
    assert set(listing) >= {"path", "bytes", "freeable", "directories", "loose", "rest"}
    assert listing["directories"]

    hist = client.get("/headroom/api/library/history").get_json()
    assert hist["range"] == "90d"
    assert 30 <= len(hist["points"]) <= 120
    last = hist["points"][-1]
    assert last[0] == model.NOW
    summary = model.build_summary()
    cats = {c["key"]: c["bytes"] for c in summary["categories"]}
    assert last[1] == cats["movies"]
    assert last[2] == cats["tv"]
    assert last[3] == cats.get("music", 0)
    assert last[4] == cats["other"]
    assert last[5] == cats.get("downloads", 0)
    assert last[6] == cats["junk"]
    assert last[7] == model.build_quota()["total"]
    assert sum(last[1:7]) == model.build_quota()["used"]
    for rng, bounds in (("7d", (30, 120)), ("30d", (30, 120)),
                        ("90d", (30, 120)), ("1y", (30, 120))):
        points = client.get("/headroom/api/library/history?range=" + rng).get_json()["points"]
        assert bounds[0] <= len(points) <= bounds[1]
        assert points[-1][1:] == last[1:]
    # A clean-up dip is visible in the year series.
    year = client.get("/headroom/api/library/history?range=1y").get_json()["points"]
    used = [sum(p[1:7]) for p in year]
    assert min(used[len(used) // 2:]) < max(used[:len(used) // 2])


def test_category_sum_equals_used():
    summary = model.build_summary()
    quota = model.build_quota()
    assert sum(c["bytes"] for c in summary["categories"]) == quota["used"]
    assert quota["used"] == 1745 * model.GiB
    assert quota["total"] == 2000 * model.GiB
    assert quota["percent"] == 87.2
    movies = next(c for c in summary["categories"] if c["key"] == "movies")
    tv = next(c for c in summary["categories"] if c["key"] == "tv")
    assert movies["bytes"] == 890 * model.GiB
    assert tv["bytes"] == 645 * model.GiB
    assert movies["count"] == 45
    assert tv["count"] == 34
    assert summary["suggested_bytes"] >= 300 * model.GiB
    assert "held_count" not in summary
    assert "held_bytes" not in summary


def test_index_math():
    movie = _entries()["movie-101"]
    assert movie["status"] == "ranked"
    assert movie["basis"] == "watched"
    assert movie["months_idle"] == model.months_idle(movie["basis_ts"])
    assert movie["index"] == model.reclaim_index(
        movie["reclaim_bytes"], movie["months_idle"], movie["favourite"])
    expected_months = round(
        (model.NOW - movie["last_watched_ts"]) / (model.MONTH_DAYS * model.DAY), 1)
    assert movie["months_idle"] == expected_months
    gib = movie["reclaim_bytes"] / float(model.GiB)
    factor = 0.5 if movie["favourite"] else 1.0
    assert movie["index"] == int(round(gib * movie["months_idle"] * factor))

    show = _entries()["show-301"]
    defaults = [s for s in show["seasons"] if s["default"]]
    assert defaults
    assert show["reclaim_bytes"] == sum(s["bytes"] for s in defaults)
    watched = [s["last_watched_ts"] for s in defaults if s["last_watched_ts"]]
    assert show["basis"] == "watched"
    assert show["basis_ts"] == max(watched)
    ranked = [s for s in show["seasons"] if s.get("index") is not None]
    assert ranked
    assert show["index"] == sum(s["index"] for s in ranked)


def test_favourite_halves_the_index():
    movie = _entries()["movie-102"]
    assert movie["favourite"] is True
    assert movie["status"] == "new"
    assert movie["rank"] is None
    show = _entries()["show-309"]
    assert show["favourite"] is True
    assert show["status"] == "ranked"
    ranked = [season for season in show["seasons"] if season.get("index") is not None]
    assert show["index"] == sum(season["index"] for season in ranked)
    assert "Favourite, so its Deletability is halved." in show["notes"]
    once = _entries()["movie-101"]
    assert once["favourite"] is False
    assert once["index"] == model.reclaim_index(
        once["reclaim_bytes"], once["months_idle"], False)
    # Working through a show is several episode plays, not a rewatch.
    plain = [e for e in _entries().values()
             if e["kind"] == "show" and e["_plays"] >= 2 and len(e["watchers"]) == 1
             and not model._show_rewatched(
                 [row for row in model._rows("get_history.json")
                  if row.get("grandparent_title") == e["title"]])]
    assert plain
    assert all(e["favourite"] is False for e in plain)
    rewatched = [e for e in _entries().values()
                 if e["kind"] == "show" and (len(e["watchers"]) >= 2 or model._show_rewatched(
                     [row for row in model._rows("get_history.json")
                      if row.get("grandparent_title") == e["title"]]))]
    assert rewatched
    assert all(e["favourite"] is True or e.get("_inactive_only") for e in rewatched)


def test_never_watched_ranks_by_age_and_size():
    entries = _entries()
    movie = entries["movie-103"]
    show = entries["show-307"]
    assert movie["never"] and show["never"]
    assert movie["basis"] == "added" and show["basis"] == "added"
    assert movie["favourite"] is False and show["favourite"] is False
    defaults = [s for s in show["seasons"] if s["default"]]
    assert show["basis_ts"] == max(s["added_ts"] for s in defaults)
    assert movie["index"] == model.reclaim_index(
        movie["reclaim_bytes"], movie["months_idle"], False)
    ranked = [s for s in show["seasons"] if s.get("index") is not None]
    assert show["index"] == sum(s["index"] for s in ranked)
    # Same formula as a watched title: only size and idle time enter the index.
    assert movie["months_idle"] == model.months_idle(movie["added_ts"])


def test_ratings_have_no_effect():
    entries = model.build_library()["entries"]
    low = next(m for m in model._load("radarr_movies.json") if m["id"] == 103)
    high = next(m for m in model._load("radarr_movies.json") if m["id"] == 112)
    assert low["ratings"]["value"] <= 5.5
    assert high["ratings"]["value"] >= 7.5
    for entry in entries:
        for key in UNUSED_ENTRY_FIELDS:
            assert key not in entry
        joined = " ".join(entry["notes"]).lower()
        assert "rated" not in joined and "rating" not in joined
        if entry["status"] == "ranked" and entry["kind"] == "movie":
            assert entry["index"] == model.reclaim_index(
                entry["reclaim_bytes"], entry["months_idle"], entry["favourite"])
        elif entry["status"] == "ranked" and entry["kind"] == "show":
            ranked = [season["index"] for season in entry["seasons"] if season.get("index") is not None]
            assert ranked and entry["index"] == sum(ranked)
    movie = _entries()["movie-103"]
    assert movie["never"] and movie["status"] == "ranked"


def test_grace_is_ninety_days():
    assert model.GRACE_DAYS == 90
    assert model._in_grace(model.NOW - 90 * model.DAY) is False
    assert model._in_grace(model.NOW - 90 * model.DAY + 1) is True
    entries = _entries()
    recent = entries["movie-106"]
    mid = entries["movie-107"]
    assert recent["added_ts"] > model.NOW - 60 * model.DAY
    assert model.NOW - 90 * model.DAY < mid["added_ts"] < model.NOW - 60 * model.DAY
    for movie in (recent, mid):
        assert movie["status"] == "new"
        assert movie["rank"] is None
        assert movie["index"] is None
        assert movie["reclaim_bytes"] == 0
        assert "Added less than 90 days ago." in movie["notes"]
    plan = model.plan(300 * model.GiB)
    assert "movie-106" not in plan["picked"]
    assert "movie-107" not in plan["picked"]


def test_torrent_items_are_selectable():
    entries = _entries()
    movie = entries["movie-113"]
    assert movie["torrent"] is True
    assert movie["status"] == "ranked"
    assert movie["reclaim_bytes"] == movie["bytes"]
    show = entries["show-305"]
    season = next(s for s in show["seasons"] if s["id"] == "season-305-2")
    assert season["torrent"] is True
    assert season["selectable"] is True
    assert season["default"] is True
    assert show["torrent"] is True
    assert all(s["selectable"] is True for s in show["seasons"])
    links = model.entry_links(movie, model.link_settings())
    assert any(link["app"] == "transmission" for link in links)
    plain = entries["movie-103"]
    assert plain["torrent"] is False
    assert all(link["app"] != "transmission"
               for link in model.entry_links(plain, model.link_settings()))
    assert not (FIXTURES / "seeding.json").exists()
    summary = model.build_summary()
    assert "held_count" not in summary


def test_default_cleanup_is_seasons_before_current():
    entries = _entries()
    lantern = entries["show-301"]
    roles = {s["number"]: s for s in lantern["seasons"]}
    assert roles[1]["role"] == "past" and roles[1]["default"] is True
    assert roles[2]["role"] == "past" and roles[2]["default"] is False
    assert roles[2]["new"] is True
    assert roles[3]["role"] == "latest" and roles[3]["default"] is False
    assert all(s["selectable"] is True for s in lantern["seasons"])
    assert lantern["reclaim_bytes"] == roles[1]["bytes"]
    assert roles[3]["note"] == "Latest season"

    airing = entries["show-311"]
    ferry = {s["number"]: s for s in airing["seasons"]}
    assert ferry[2]["role"] != "past"
    assert ferry[2]["selectable"] is True

    ended = entries["show-305"]
    assert ended["show_status"] == "ended"
    assert ended["last_watched_ts"] < model.NOW - 365 * model.DAY
    latest = max(s["number"] for s in ended["seasons"])
    assert all(s["selectable"] for s in ended["seasons"])
    assert all(s["role"] == "past" and s["default"] for s in ended["seasons"] if s["number"] < latest)
    assert next(s for s in ended["seasons"] if s["number"] == latest)["role"] == "latest"
    assert next(s for s in ended["seasons"] if s["number"] == latest)["default"] is False

    idle = entries["show-308"]
    assert idle["show_status"] == "continuing"
    assert idle["last_watched_ts"] < model.NOW - 365 * model.DAY
    current = [s for s in idle["seasons"] if s["role"] in ("latest", "airing")]
    assert current
    assert all(s["default"] is False and s["selectable"] is True for s in current)
    assert any(s["role"] == "past" and s["default"] for s in idle["seasons"])


def test_abandoned_show_counts_every_season():
    show = _entries()["show-310"]
    assert show["_abandoned"] is True
    assert show["status"] == "ranked"
    latest = max(season["number"] for season in show["seasons"])
    assert all(season["role"] == "past" for season in show["seasons"] if season["number"] < latest)
    assert next(season for season in show["seasons"] if season["number"] == latest)["default"] is False
    assert all(season["selectable"] for season in show["seasons"])
    episodes = set()
    for row in model._rows("get_history.json"):
        if row.get("grandparent_title") == "Brass Aviary":
            episodes.add(row["media_index"])
    assert 0 < len(episodes) <= 3
    assert show["last_watched_ts"] < model.NOW - 90 * model.DAY


def test_inactive_viewer_cancels_favourite():
    movie = _entries()["movie-110"]
    assert movie["watchers"]
    assert all(w["name"] == "Wren" and w["inactive"] for w in movie["watchers"])
    assert movie["favourite"] is False
    assert movie["status"] == "ranked"
    assert movie["index"] == model.reclaim_index(
        movie["reclaim_bytes"], movie["months_idle"], False)
    assert any("inactive" in note for note in movie["notes"])
    users = model._rows("get_users_table.json")
    wren = next(u for u in users if u["friendly_name"] == "Wren")
    assert wren["last_seen"] < model.NOW - 182 * model.DAY
    nora = next(u for u in users if u["friendly_name"] == "Nora")
    assert nora["last_seen"] > model.NOW - 30 * model.DAY


def test_watchers_and_history_shape():
    entries = _entries()
    multi = entries["movie-108"]
    names = [w["name"] for w in multi["watchers"]]
    assert set(names) == {"Nora", "Theo"}
    stamps = [w["last_watched_ts"] for w in multi["watchers"]]
    assert stamps == sorted(stamps, reverse=True)
    for watcher in multi["watchers"]:
        assert set(watcher) >= {
            "name", "initial", "hue", "inactive", "last_watched_ts",
            "progress", "count", "history",
        }
        assert watcher["progress"] == "Watched"
        assert watcher["count"] == len(watcher["history"])
        times = [row["ts"] for row in watcher["history"]]
        assert times == sorted(times, reverse=True)
        for row in watcher["history"]:
            assert row["episode"] is None
            assert 0 <= row["percent"] <= 100
            assert isinstance(row["complete"], bool)

    partial = entries["movie-112"]
    sam = partial["watchers"][0]
    assert sam["name"] == "Sam"
    assert sam["progress"] == "Stopped at 42%"
    assert sam["history"][0]["percent"] == 42
    assert sam["history"][0]["complete"] is False

    show = entries["show-301"]
    nora = next(w for w in show["watchers"] if w["name"] == "Nora")
    assert nora["progress"].startswith("Reached S")
    assert nora["count"] >= 1
    assert nora["history"][0]["episode"].startswith("S")
    assert any(not row["complete"] for row in nora["history"])

    history = model._rows("get_history.json")
    assert history
    assert all("percent_complete" in row and "watched_status" in row for row in history)
    assert any(str(row.get("watched_status")) == "0" for row in history)


def test_plan_is_a_prefix_of_the_ranking(env):
    entries = model.build_library()["entries"]
    target = 300 * model.GiB
    result = model.plan(target, entries=entries)
    assert result["met"] is True
    assert result["bytes"] >= target
    assert result["available_bytes"] >= result["bytes"]
    ranked = [e for e in entries if e["status"] == "ranked"]
    expected = []
    total = 0
    for entry in ranked:
        if total >= target:
            break
        if entry["kept"] or entry["reclaim_bytes"] <= 0:
            continue
        expected.append(entry["id"])
        total += entry["reclaim_bytes"]
    assert result["picked"] == expected
    assert result["bytes"] == total
    # The last pick is required: dropping it falls short, and nothing after it was taken.
    last = next(e for e in ranked if e["id"] == result["picked"][-1])
    assert result["bytes"] - last["reclaim_bytes"] < target

    excluded = model.plan(target, exclude_ids=result["picked"][:1], entries=entries)
    assert result["picked"][0] not in excluded["picked"]

    client = _client(env)
    ok = client.get("/headroom/api/plan?target_gb=300")
    assert ok.status_code == 200
    body = ok.get_json()
    assert set(body) >= {"target_bytes", "picked", "bytes", "met", "available_bytes"}
    assert body["target_bytes"] == target
    assert body["picked"] == result["picked"]
    for bad in ("", "0", "-4", "nope", "2001"):
        resp = client.get("/headroom/api/plan?target_gb=" + bad)
        assert resp.status_code == 400
    missing = client.get("/headroom/api/plan")
    assert missing.status_code == 400
    short = model.plan(1900 * model.GiB, entries=entries)
    assert short["met"] is False
    assert short["bytes"] == short["available_bytes"]


def test_oversized_rule_ignores_watch_history():
    expected = model.oversized_expected("movie", 173, "1080p")
    assert expected == int(173 * 60 * 3.5 * 1000000 / 8)
    size = int(round(20.80 * model.GiB))
    assert model.is_oversized("movie", size, expected)
    assert size - expected == size - int(173 * 60 * 3.5 * 1000000 / 8)
    assert not model.is_oversized("movie", expected * 2 - 1, expected)
    assert model.oversized_resolution(None, 1920, 800, "") == "1080p"
    assert model.oversized_resolution(576, None, None, "") == "480p"

    library = model.build_library()
    oversized = model.build_oversized(library)
    ids = {row["id"] for row in oversized}
    assert "movie-101" in ids
    assert "movie-103" in ids
    # A favourite remux stays on the list. Watch history does not exclude it.
    favourite = next(row for row in library["oversized_src"] if row["id"] == "movie-102")
    expected = model.oversized_expected(
        "movie",
        model.oversized_runtime_min(favourite.get("_file_runtime"), favourite.get("_manager_runtime")),
        model.oversized_resolution(favourite.get("_quality_resolution"), None, None, favourite.get("_file_path") or ""),
    )
    if model.is_oversized("movie", int(favourite["bytes"]), expected):
        assert "movie-102" in ids
    rewatched = [entry for entry in library["entries"]
                 if entry["kind"] == "movie" and int(entry.get("_plays") or 0) > 1]
    assert any(entry["id"] in ids for entry in rewatched)
    for row in oversized:
        kind = "tv" if row["kind"] == "season" else "movie"
        if row["kind"] == "season" and not row.get("fallback"):
            assert row["bytes"] >= row["typical_bytes"]
            assert row["savings_bytes"] >= 2 * model.GiB
        else:
            assert model.is_oversized(kind, row["bytes"], row["typical_bytes"]) or (
                row["kind"] == "season" and row["savings_bytes"] >= 2 * model.GiB)
        assert row["summary"]
        assert "watchers" in row
        assert "viewers" not in row
        assert "seeding" not in row
        assert "torrent" in row


def test_entries_contract_and_links(env):
    client = _client(env)
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    body = client.get("/headroom/reclaim").data.decode("utf-8")
    assert "Copper Lanterns" in body
    entries = model.build_library()["entries"]
    ranked = [e for e in entries if e["status"] == "ranked"]
    others = [e for e in entries if e["status"] != "ranked"]
    assert [e["index"] for e in ranked] == sorted(
        [e["index"] for e in ranked], reverse=True)
    assert [e["bytes"] for e in others] == sorted(
        [e["bytes"] for e in others], reverse=True)
    assert entries[:len(ranked)] == ranked
    assert [e["rank"] for e in ranked] == list(range(1, len(ranked) + 1))
    sample = next(e for e in entries if e["id"] == "movie-103")
    for key in ("id", "kind", "title", "year", "bytes", "reclaim_bytes", "status",
                "rank", "index", "months_idle", "basis", "basis_ts", "favourite",
                "kept", "never", "added_ts", "last_watched_ts", "torrent", "notes",
                "watchers", "manager", "monitored", "quality", "codec", "path",
                "episodes"):
        assert key in sample
    assert sample["status"] in ("ranked", "new", "protected")
    assert 0 <= len(sample["notes"]) <= 3
    joined = " ".join(sample["notes"]).lower()
    assert "index" not in joined and "month" not in joined
    show = next(e for e in entries if e["kind"] == "show")
    assert show["show_status"] in ("continuing", "ended")
    assert show["seasons"]
    for season in show["seasons"]:
        assert set(season) >= {
            "id", "number", "bytes", "episodes", "role", "default", "selectable",
            "new", "note", "last_watched_ts", "added_ts", "torrent",
        }
        assert season["id"].startswith("season-")
        assert season["selectable"] is True
        assert season["role"] in ("past", "latest", "airing")
    links = model.entry_links(sample, model.link_settings())
    apps = {link["app"] for link in links}
    assert {"radarr", "plex", "tautulli"} <= apps
    assert all(link["url"].startswith("https://") for link in links)
    assert all("apikey" not in link["url"].lower() and "token" not in link["url"].lower()
               for link in links)
    radarr = next(link for link in links if link["app"] == "radarr")
    assert "/movie/" in radarr["url"]
    torrent = next(e for e in entries if e["id"] == "movie-104")
    t_links = model.entry_links(torrent, model.link_settings())
    assert any(link["app"] == "transmission" and link["url"].endswith("/transmission/web/")
               for link in t_links)
    public = []
    for entry in entries:
        row = model.public_entry(entry)
        row["poster_url"] = None
        row["links"] = []
        public.append(row)
    decorated, _over = model.decorate(entries, [], model.link_settings(), lambda key: "/art/" + key)
    assert decorated[0]["poster_url"]
    assert "links" in decorated[0]
    nulls = [e for e in entries if e["poster_key"] is None]
    assert nulls


def test_poster_art_route(env):
    if not (TEMPLATES / "poster.svg").is_file():
        pytest.skip("poster template is not in the tree yet")
    client = _client(env)
    resp = client.get("/headroom/art/movie-101")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    assert b"<svg" in resp.data
    assert b"Glass Harbor" in resp.data
    season = client.get("/headroom/art/season-301-1")
    assert season.status_code == 200
    missing = client.get("/headroom/art/movie-999")
    assert missing.status_code == 200
    assert missing.mimetype == "image/svg+xml"
    gone = client.get("/headroom/art/plex-999999")
    assert gone.status_code == 200
    assert b"<svg" in gone.data
    spec = model.art_spec("movie-101")
    assert 0 <= spec["hue"] <= 359
    assert spec["variant"] in (0, 1, 2, 3)


def test_links_config(env):
    _cfg, _store, _mon, conf = env
    conf.write_text(conf.read_text() + "\n[links]\nradarr_url = ftp://radarr.example\n")
    with pytest.raises(ConfigError):
        load_config(str(conf))
    conf.write_text(conf.read_text().replace("ftp://radarr.example", "https://radarr.example"))
    cfg = load_config(str(conf))
    assert cfg.radarr_url == "https://radarr.example"
    links = model.link_settings(cfg)
    assert links["radarr_url"] == "https://radarr.example"
    assert links["sonarr_url"] == "https://sonarr.example"


def test_static_assets_are_cached(env):
    client = _client(env)
    version = client.application.config["HEADROOM_ASSET_VERSION"]
    css = client.get("/headroom/static/preview/preview.css?v=" + version)
    assert css.status_code == 200
    assert "max-age=31536000" in css.headers.get("Cache-Control", "")
    assert "immutable" in css.headers.get("Cache-Control", "")
    for path in ("", "?v=1.2.4"):
        stale = client.get("/headroom/static/preview/preview.css" + path)
        assert stale.status_code == 200
        assert stale.headers.get("Cache-Control") == "no-cache"


def test_theme_defaults_to_system_and_phone_uses_one_more_menu(env):
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    client = _client(env)
    body = client.get("/headroom/").data.decode("utf-8")
    assert 'data-theme-choice="system"' in body
    assert 'data-theme-choice="light"' in body
    assert 'data-theme-choice="dark"' in body
    assert "data-theme-toggle" not in body
    assert "phone-tools" not in body
    assert 'href="/headroom/settings"' in body
    assert 'href="/headroom/more"' not in body
    assert "phone-more" not in body
    assert "Settings" in body
    assert 'savedTheme === "light" || savedTheme === "dark"' in body
    assert 'removeAttribute("data-theme")' in body
    css = client.get("/headroom/static/preview/preview.css").data.decode("utf-8")
    assert ':root:not([data-theme="light"])' in css
    js = client.get("/headroom/static/preview/preview.js").data.decode("utf-8")
    assert 'return "system"' in js
    assert "prefers-color-scheme: dark" in js


def test_codec_family_normalizes_common_names():
    assert model.codec_family("x264") == "H.264"
    assert model.codec_family("AVC") == "H.264"
    assert model.codec_family("h265") == "HEVC"
    assert model.codec_family("HEVC") == "HEVC"
    assert model.codec_family("av1") == "AV1"
    assert model.codec_family("") == "Unknown"


def test_tree_and_empty_state():
    tree = model.build_tree()
    assert tree["name"] == "Used"
    assert tree["bytes"] == model.build_quota()["used"]
    keys = [child["key"] for child in tree["children"]]
    assert keys == ["movies", "tv", "music", "other", "downloads", "junk"]
    movies = next(child for child in tree["children"] if child["key"] == "movies")
    movie_groups = [child["name"] for child in movies["children"]]
    assert "Standalone" not in movie_groups
    assert "Harbor Lights" in movie_groups
    harbour = next(child for child in movies["children"] if child["name"] == "Harbor Lights")
    assert harbour["children"]
    assert all(child.get("children") or child.get("id") for child in movies["children"])
    tv = next(child for child in tree["children"] if child["key"] == "tv")
    assert tv["children"][0]["children"]
    season = tv["children"][0]["children"][0]
    assert season["children"]
    sliced = model.chart_slice(tree, 2)
    sliced_movies = next(child for child in sliced["children"] if child["key"] == "movies")
    sliced_harbour = next(child for child in sliced_movies["children"] if child["name"] == "Harbor Lights")
    assert sliced_harbour.get("more")
    assert "children" not in sliced_harbour
    zoomed = model.chart_payload("collection-Harbor Lights")
    assert zoomed["children"]
    assert all("children" not in film or not film.get("children") for film in zoomed["children"])
    look = model.build_look()
    assert look["incomplete"]["count"] == 2
    assert look["h264"]["count"] > 0
    assert look["h264"]["saving_bytes"] == look["h264"]["bytes"] // 2 or look["h264"]["saving_bytes"] > 0
    assert look["music"]["count"] == 3184
    assert look["uhd"]["count"] > 0
    assert look["never"]["count"] > 0
    data = model.page_data("empty")
    assert data["entries"] == []
    assert data["oversized"] == []
    assert data["summary"]["suggested_count"] == 0
    assert data["summary"]["oversized_count"] == 0
    assert sum(c["bytes"] for c in data["summary"]["categories"]) == data["quota_raw"]["used"]


def test_filters():
    assert model.format_size(None) == "–"
    assert model.format_size(0) == "0\u00a0B"
    assert model.format_size(19) == "< 0.1\u00a0MB"
    assert model.format_size(980 * 1024 ** 2) == "980\u00a0MB"
    assert model.format_size(7 * 1024 ** 3) == "7.0\u00a0GB"
    assert model.format_size(int(24.3 * 1024 ** 3)) == "24.3\u00a0GB"
    assert model.format_size(612 * 1024 ** 3) == "612\u00a0GB"
    assert model.format_size(int(1.74 * 1024 ** 4)) == "1.74\u00a0TB"
    assert model.format_size(1025 * 1024 ** 3) == "1.00\u00a0TB"
    assert model.format_count(11510) == "11,510"
    assert model.plural(1, "file") == "1 file"
    assert model.plural(2, "file") == "2 files"
    assert model.display_name("soomarshall@hotmail.com") == "soomarshall"
    assert model.format_ago(None) == "never"
    assert model.format_ago(model.NOW) == "today"
    assert model.format_ago(model.NOW - 86400) == "yesterday"
    assert model.format_ago(model.NOW - 3 * 86400) == "3 days ago"
    assert model.format_ago(model.NOW - 35 * 86400) == "5 weeks ago"
    assert model.format_day(model.NOW) == "27 Dec 2026"


def _walk_names(obj, keys):
    found = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in keys and isinstance(value, str) and value:
                found.append(value)
            found.extend(_walk_names(value, keys))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_walk_names(item, keys))
    return found


def test_fixture_usernames_are_from_the_cast():
    names = []
    for path in FIXTURES.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        names.extend(_walk_names(payload, {"user", "username", "friendly_name"}))
    assert names
    assert set(names) <= CAST


def test_junk_category_matches_report_freeable():
    summary = model.build_summary()
    report = model.build_report()
    junk_cat = next(c for c in summary["categories"] if c["key"] == "junk")
    other_cat = next(c for c in summary["categories"] if c["key"] == "other")
    leftover_freeable = sum(it["freeable"] for it in report["leftovers"]["items"])
    junk_freeable = sum(it["freeable"] for it in report["junk"])
    assert leftover_freeable + junk_freeable == junk_cat["bytes"]
    assert leftover_freeable + junk_freeable == summary["junk_bytes"]
    assert other_cat["bytes"] == 180 * model.GiB
    downloads = model.dir_listing("downloads")
    assert downloads["bytes"] == other_cat["bytes"] + leftover_freeable


def test_preview_uses_configured_thresholds(env):
    if not _templates_ready():
        pytest.skip("preview templates are not in the tree yet")
    cfg, store, mon, _conf = env
    cfg.warning, cfg.high, cfg.critical = 90.0, 95.0, 99.0
    body = create_app(cfg, store, mon).test_client().get("/headroom/").data.decode("utf-8")
    assert "chip-warning" not in body
    cfg.warning, cfg.high, cfg.critical = 80.0, 90.0, 95.0
    body = create_app(cfg, store, mon).test_client().get("/headroom/").data.decode("utf-8")
    assert "chip-warning" in body


def test_incomplete_delete_requires_a_password(env):
    client = _client(env)
    denied = client.post("/headroom/api/look/incomplete/plan", json={"ids": ["partial-1"]})
    assert denied.status_code == 403
    page = client.get("/headroom/look/incomplete", follow_redirects=True)
    assert page.status_code == 200
    assert b"Star.Wars" in page.data
    assert b"Revenge.of.the.Sith" in page.data
    assert b"mkv.part" in page.data
    h264 = client.get("/headroom/look/h264", follow_redirects=True)
    assert h264.status_code == 200
    assert b"estimate" in h264.data
    assert b"Radarr" in h264.data or b"Sonarr" in h264.data


def test_kept_entries_stay_ranked_but_leave_the_plan():
    entries = _entries()
    kept_movie = entries["movie-108"]
    kept_show = entries["show-304"]
    assert kept_movie["kept"] is True
    assert kept_show["kept"] is True
    assert kept_movie["kept"] is True
    assert kept_show["status"] in ("ranked", "new", "protected")
    assert kept_show["rank"] is not None or kept_show["status"] != "ranked"
    assert all(season["selectable"] for season in kept_show["seasons"])
    summary = model.build_summary()
    ranked_ids = {e["id"] for e in entries.values()
                  if e["status"] == "ranked" and not e["kept"]}
    assert summary["suggested_count"] == len(ranked_ids)
    assert "movie-108" not in model.plan(300 * model.GiB)["picked"]
    assert "show-304" not in model.plan(300 * model.GiB)["picked"]


def test_abandoned_requires_unfinished_show():
    plays = [
        {"friendly_name": "Sam", "user": "Sam", "date": model.NOW - 140 * model.DAY,
         "parent_media_index": "1", "media_index": "1"},
        {"friendly_name": "Sam", "user": "Sam", "date": model.NOW - 140 * model.DAY,
         "parent_media_index": "1", "media_index": "2"},
        {"friendly_name": "Sam", "user": "Sam", "date": model.NOW - 140 * model.DAY,
         "parent_media_index": "1", "media_index": "3"},
    ]
    last = model.NOW - 140 * model.DAY
    assert model._abandoned(plays, last, 3) is False
    assert model._abandoned(plays[:2], last, 18) is True
    brass = _entries()["show-310"]
    assert brass["_abandoned"] is True


def test_keep_ids_replace_fixture_list(env):
    entries = model.build_library()["entries"]
    target = 300 * model.GiB
    default = model.plan(target, entries=entries)
    replaced = model.plan(target, entries=entries, keep_ids=["show-302"])
    assert "show-302" in default["picked"]
    assert "show-302" not in replaced["picked"]
    cleared = model.plan(target, entries=entries, keep_ids=[])
    assert cleared["available_bytes"] >= default["available_bytes"]
    client = _client(env)
    body = client.get("/headroom/api/plan?target_gb=300&keep=show-302").get_json()
    assert "show-302" not in body["picked"]
    empty = client.get("/headroom/api/plan?target_gb=300&keep=").get_json()
    assert empty["met"] is True


def test_chart_endpoint_serves_two_levels(env):
    client = _client(env)
    top = client.get("/headroom/api/chart").get_json()
    assert top["key"] == "used"
    keys = [child["key"] for child in top["children"]]
    assert keys[:2] == ["movies", "tv"]
    movies = next(child for child in top["children"] if child["key"] == "movies")
    harbour = next(child for child in movies["children"] if child["name"] == "Harbor Lights")
    assert harbour.get("children")
    assert "more" not in harbour
    zoomed = client.get("/headroom/api/chart?id=collection-Harbor%20Lights").get_json()
    assert zoomed["name"] == "Harbor Lights"
    assert zoomed["children"]
    assert client.get("/headroom/api/chart?id=missing-node").status_code == 404
    body = client.get("/headroom/").data.decode("utf-8")
    assert "Colour by" not in body
    tree_json = body.split('id="tree-data">', 1)[1].split("</script>", 1)[0]
    assert "episode-" not in tree_json
    assert "Standalone" not in tree_json


def test_latest_over_time_matches_where_it_goes(env):
    client = _client(env)
    summary = model.build_summary()
    cats = {row["key"]: row["bytes"] for row in summary["categories"]}
    last = client.get("/headroom/api/library/history?range=7d").get_json()["points"][-1]
    assert last[1] == cats["movies"]
    assert last[2] == cats["tv"]
    assert last[3] == cats.get("music", 0)
    assert last[4] == cats["other"]
    assert last[5] == cats.get("downloads", 0)
    assert last[6] == cats["junk"]
    assert sum(last[1:7]) == model.build_quota()["used"]


def test_design_review_pages_keep_labels_and_add_structure(env):
    client = _client(env)
    overview = client.get("/headroom/").data.decode("utf-8")
    assert "free" in overview
    assert "Where it goes" in overview
    assert "Also worth a look" in overview
    assert "Next to go" in overview
    reclaim = client.get("/headroom/reclaim").data.decode("utf-8")
    assert "Reclaim" in reclaim
    assert "Deletability" in reclaim
    assert "Search titles" in reclaim
    assert "Movies" in reclaim and "TV Shows" in reclaim
    assert "Review deletion" in reclaim
    assert "Kept by you" in reclaim
    look = client.get("/headroom/look/incomplete", follow_redirects=True).data.decode("utf-8")
    assert "Incomplete downloads" in look
    assert "‹ Reclaim" in look
    assert "Review deletion…" in look
    h264 = client.get("/headroom/look/h264", follow_redirects=True).data.decode("utf-8")
    assert "data-swap-sheet" not in h264
    assert "data-replace-sheet" not in h264
    assert "data-replace-config" in h264
    assert "Swap" in h264


def test_bulk_replace_search_is_independent(env):
    client = _client(env)
    first = client.get("/headroom/api/replace/search?id=movie-101&efficient=1").get_json()
    second = client.get("/headroom/api/replace/search?id=movie-101&efficient=1").get_json()
    assert first["releases"]
    assert second["releases"]
    assert first["releases"][0]["guid"] == second["releases"][0]["guid"]


def test_notes_do_not_restate_the_index():
    for entry in model.build_library()["entries"]:
        assert len(entry["notes"]) <= 3
        joined = " ".join(entry["notes"]).lower()
        assert "month" not in joined
        assert "gib" not in joined and " gb" not in joined
        assert str(entry["index"]) not in joined if entry["index"] is not None else True
