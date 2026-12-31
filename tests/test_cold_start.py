"""Cold process page loads must not rebuild or parse the library blobs."""

import json
import time
from copy import deepcopy
from pathlib import Path

from headroom import library
from headroom.app import create_app
from headroom.preview import model
from headroom.storage import Store
from test_backend import live_env
from test_preview import _client, env
from test_watched import _payloads


RADARR_MOVIES = 522
SONARR_SERIES = 202
PLEX_ONLY_MOVIES = 233
TORRENTS = 346
HISTORY_ROWS = 82000
THUMBS = 776


def _wrap(rows):
    return {"response": {"result": "success", "data": {"data": rows}}}


def _inflate(payloads):
    movies = list(payloads["radarr_movies.json"])
    base_movie = deepcopy(movies[0])
    while len(movies) < RADARR_MOVIES:
        row = deepcopy(base_movie)
        n = len(movies) + 1
        row["id"] = 10000 + n
        row["title"] = "Catalog Movie %d" % n
        row["year"] = 2000 + (n % 20)
        row["tmdbId"] = 800000 + n
        row["path"] = "/movies/Catalog Movie %d" % n
        row["_thumb"] = "/library/metadata/%d/thumb" % n
        movies.append(row)
    series = list(payloads["sonarr_series.json"])
    base_show = deepcopy(series[0])
    while len(series) < SONARR_SERIES:
        row = deepcopy(base_show)
        n = len(series) + 1
        row["id"] = 20000 + n
        row["title"] = "Catalog Show %d" % n
        row["year"] = 2000 + (n % 20)
        row["tvdbId"] = 900000 + n
        row["path"] = "/tv/Catalog Show %d" % n
        row["_thumb"] = "/library/metadata/s%d/thumb" % n
        series.append(row)
    plex_movies = []
    for n in range(PLEX_ONLY_MOVIES):
        plex_movies.append({
            "id": "plex-%d" % (30000 + n),
            "rating_key": str(30000 + n),
            "title": "Plex Only %d" % n,
            "year": 1990 + (n % 30),
            "bytes": 2 * 1024 ** 3,
            "added_at": 1600000000,
            "thumb": "/library/metadata/p%d/thumb" % n,
            "guids": [],
            "files": [],
            "path": "/plex/Plex Only %d" % n,
        })
    torrent_ids = ["movie-%d" % (10000 + n) for n in range(1, TORRENTS + 1)]
    torrents = [{"name": "torrent-%d" % n, "paths": ["/downloads/%d" % n]} for n in range(TORRENTS)]
    history = []
    for n in range(HISTORY_ROWS):
        history.append({
            "id": n + 1,
            "date": 1700000000 + n,
            "user": "mira",
            "friendly_name": "Mira",
            "media_type": "movie",
            "rating_key": str(10001 + (n % 40)),
            "title": "Catalog Movie %d" % ((n % RADARR_MOVIES) + 1),
            "year": 2000,
            "guid": "",
            "percent_complete": "100",
            "watched_status": "1",
        })
    payloads = dict(payloads)
    payloads["radarr_movies.json"] = movies
    payloads["sonarr_series.json"] = series
    payloads["plex_movies.json"] = plex_movies
    payloads["torrents.json"] = torrent_ids
    payloads["_torrents"] = torrents
    payloads["get_history.json"] = _wrap(history)
    payloads["category_events.json"] = []
    media = payloads["get_library_media_info_movies.json"]["response"]["data"]["data"]
    payloads["get_library_media_info_movies.json"] = _wrap(list(media))
    # The inflated snapshot is a stand-in live library, not the sample titles.
    for movie in movies:
        path = str(movie.get("path") or "")
        if path.startswith("/home/preview/"):
            movie["path"] = path.replace("/home/preview/", "/srv/library/")
            movie["title"] = "Live " + str(movie.get("title") or "")
    for show in series:
        path = str(show.get("path") or "")
        if path.startswith("/home/preview/"):
            show["path"] = path.replace("/home/preview/", "/srv/library/")
            show["title"] = "Live " + str(show.get("title") or "")
    payloads["radarr_movies.json"] = movies
    payloads["sonarr_series.json"] = series
    payloads["look.json"] = {"incomplete": [], "music": {"bytes": 0, "files": 0, "artists": []}}
    return payloads, movies, series, history


def test_cold_process_serves_pages_from_the_saved_view(live_env, monkeypatch):
    cfg, store, mon, _fake, _conf = live_env
    payloads, movies, series, history = _inflate(_payloads())
    started = time.time()
    view = library._build_view(payloads, int(time.time()), store)
    build_s = time.time() - started
    store.save_library_state(
        payloads=payloads, movies=movies, series=series, view=view,
        synced_at=int(time.time()), library_at=int(time.time()),
        poster_index={
            "movies": {int(movie["id"]): movie for movie in movies},
            "series": {int(show["id"]): show for show in series},
            "plex_movies": {row["id"]: row for row in payloads["plex_movies.json"]},
            "episode_files": {},
            "torrents": payloads["_torrents"],
            "thumbs": {},
        },
    )
    store.add_history(history)
    for n in range(THUMBS):
        store.save_plex_meta(str(n), "stamp", "/thumb/%d" % n, {"rating_key": str(n)})
    store.set_schema_version(2)

    cold = Store(cfg.db_path)
    blob_loads = {"count": 0}
    original = cold.library_state

    def guarded():
        blob_loads["count"] += 1
        raise AssertionError("cold page request loaded library blobs")

    cold.library_state = guarded
    client = create_app(cfg, cold, mon).test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Basic bWU6cHc="

    timings = {}
    for path in ("/headroom/", "/headroom/reclaim"):
        mark = time.time()
        page = client.get(path)
        timings[path] = time.time() - mark
        assert page.status_code == 200, page.data[:200]
        assert b"Catalog Movie" in page.data or b"Copper Lanterns" in page.data or path.endswith("/")
    warm = time.time()
    again = client.get("/headroom/reclaim")
    timings["warm /headroom/reclaim"] = time.time() - warm
    assert again.status_code == 200
    print("cold-start build %.2fs; pages %s; blob loads %d" % (
        build_s, {key: round(value, 3) for key, value in timings.items()}, blob_loads["count"]))
    assert blob_loads["count"] == 0
    assert timings["/headroom/"] < 2.0
    assert timings["/headroom/reclaim"] < 2.0
    assert original is not None


def test_item_history_is_a_keyed_lookup(live_env):
    cfg, store, mon, _fake, _conf = live_env
    payloads, movies, series, history = _inflate(_payloads())
    history.append({
        "id": HISTORY_ROWS + 1,
        "date": 1700002000,
        "user": "mira",
        "friendly_name": "Mira",
        "media_type": "movie",
        "rating_key": "10001",
            "title": "Live The Glass Harbor",
        "year": 2019,
        "guid": "",
        "percent_complete": "100",
        "watched_status": "1",
    })
    payloads["get_history.json"] = _wrap(history)
    store.add_history(history)
    view = library._build_view(payloads, int(time.time()), store)
    store.save_library_state(
        payloads=payloads, movies=movies, series=series, view=view,
        synced_at=int(time.time()), library_at=int(time.time()),
        poster_index={
            "movies": {int(movie["id"]): movie for movie in movies},
            "series": {int(show["id"]): show for show in series},
            "plex_movies": {},
            "episode_files": {},
            "torrents": [],
            "thumbs": {},
        },
    )
    store.set_schema_version(2)
    cold = Store(cfg.db_path)

    def no_scan():
        raise AssertionError("item history scanned every play")

    cold.history_rows = no_scan
    client = create_app(cfg, cold, mon).test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Basic bWU6cHc="
    assert client.get("/headroom/reclaim").status_code == 200
    started = time.time()
    resp = client.get("/headroom/api/library/item-history?id=movie-101")
    elapsed = time.time() - started
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["watchers"]
    assert data["watchers"][0]["history"]
    print("item-history %.3fs" % elapsed)
    assert elapsed < 0.2


def test_reclaim_row_copy(env):
    client = _client(env)
    body = client.get("/headroom/reclaim").data.decode("utf-8")
    assert "Deletability" in body
    assert "Added " in body
    assert "data-rank" not in body
    assert "data-rank" not in body
    assert ">index " not in body
    detail = client.get("/headroom/api/library/item-detail?id=movie-101").data.decode("utf-8")
    assert "×" not in detail
    assert "history-skeleton" in detail


def test_library_meta_does_not_read_payload_blobs(tmp_path):
    store = Store(tmp_path / "headroom.db")
    store.save_library_state(
        payloads={"blob": "x" * 200000},
        movies=[{"id": 1}],
        series=[{"id": 2}],
        view={"chart": {"key": "used"}, "category_events": [], "watch_version": model.WATCH_VERSION,
              "entries": []},
        synced_at=1,
    )
    store.close()
    raw = Path(store.path).read_bytes()
    assert b"x" * 1000 in raw
    cold = Store(store.path)
    try:
        started = time.time()
        meta = cold.library_meta()
        elapsed = time.time() - started
        assert meta["has_payloads"] is True
        assert meta["payloads"] is None
        assert meta["view"]["watch_version"] == model.WATCH_VERSION
        assert elapsed < 0.5
        state = cold.library_state()
        assert state["payloads"]["blob"].startswith("x")
        assert state["movies"][0]["id"] == 1
    finally:
        cold.close()


def test_old_library_state_blobs_migrate(tmp_path):
    path = tmp_path / "legacy.db"
    store = Store(path)
    store.save_library_state(payloads={"ok": True}, movies=[{"id": 3}], series=[], view={"chart": {}})
    import sqlite3
    db = sqlite3.connect(path)
    db.execute(
        "UPDATE library_state SET payloads = ?, movies = ?, series = ? WHERE id = 1",
        (json.dumps({"ok": True}), json.dumps([{"id": 3}]), json.dumps([])),
    )
    db.execute("DELETE FROM library_blobs")
    db.commit()
    db.close()
    migrated = Store(path)
    state = migrated.library_state()
    assert state["payloads"] == {"ok": True}
    assert state["movies"] == [{"id": 3}]
    meta = migrated.library_meta()
    assert meta["has_payloads"] is True
    assert meta["payloads"] is None
