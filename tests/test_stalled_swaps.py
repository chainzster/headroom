import time
from types import SimpleNamespace

import pytest

from headroom import library, replace, stalls
from headroom.config import ConfigError, load_config
from headroom.preview import model
from headroom.servarr import ServiceError
from headroom.storage import Store

G = 1024 ** 3
H = 3600


def rel(guid, size=4 * G, title=None, rejected=None):
    row = {
        "guid": guid, "indexerId": 1,
        "title": title or ("First.Film.2018.1080p.WEB-DL.x265-%s" % guid),
        "size": size, "seeders": 10, "videoCodec": "x265",
        "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
    }
    if rejected:
        row.update(rejected=True, rejections=[rejected])
    return row


@pytest.fixture
def e(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=2_000_000_000.0)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    cfg = SimpleNamespace(base_url="", library_source="live", radarr_url="http://r",
                          radarr_api_key="r", sonarr_url="http://s", sonarr_api_key="s",
                          tr_enabled=False, stall_start_hours=24, stall_progress_hours=48)
    store = Store(tmp_path / "db.sqlite")
    view = {"entries": [
        {"id": "movie-1", "kind": "movie", "title": "First Film", "bytes": 20 * G},
        {"id": "show-3", "kind": "show", "title": "Show", "bytes": 20 * G,
         "seasons": [{"id": "season-3-1", "bytes": 20 * G}]},
    ]}
    x = SimpleNamespace(cfg=cfg, store=store, clock=clock, queue=[], releases=[], removed=[],
                        grabs=[], notices=[], blocklist=[], size=20 * G, delete_error=False,
                        search_errors=False)

    class Client:
        def __init__(self, *a, **k):
            pass

        def movie(self, ident):
            return {"id": ident, "path": "/library/First Film", "title": "First Film",
                    "movieFile": {"id": 9, "size": x.size, "path": "/library/First Film/a.mkv"}}

        def queue(self):
            return list(x.queue)

        def delete(self, path, query=None):
            if x.delete_error:
                raise ServiceError("Radarr", "unavailable", 503)
            assert path.startswith("/api/v3/queue/")
            x.removed.append((path, query))
            ident = int(path.rsplit("/", 1)[1])
            row = next(q for q in x.queue if q["id"] == ident)
            x.queue = [q for q in x.queue if q.get("downloadId") != row.get("downloadId")]

        def get(self, path, query=None):
            if path == "/api/v3/blocklist/movie":
                return list(x.blocklist)
            if path == "/api/v3/blocklist":
                return {"records": list(x.blocklist), "totalRecords": len(x.blocklist)}
            if path in ("/api/v3/history/movie", "/api/v3/history/series"):
                return list(getattr(x, "history", []))
            raise AssertionError(path)

        def releases(self, *args, **kwargs):
            if x.search_errors:
                raise ServiceError("Radarr", "indexer unavailable", 503)
            if "episode_id" in kwargs:
                return [dict(r, title=r["title"].replace("First.Film.2018",
                             "Show.S01E%02d" % (int(kwargs["episode_id"]) - 100)))
                        for r in x.releases]
            return list(x.releases)

        def quality_profiles(self):
            return []

        def series_one(self, sid):
            return {"id": sid, "title": "Show", "path": "/library/Show"}

        def episodes(self, sid, include_file=False):
            rows = []
            for n in (1, 2):
                rows.append({"id": 100 + n, "seasonNumber": 1, "hasFile": True,
                             "episodeFileId": 200 + n,
                             "episodeFile": {"id": 200 + n, "size": 10 * G,
                                             "path": "/library/Show/e%d.mkv" % n}})
            return rows

        def episode_files(self, sid):
            return [{"id": 200 + n, "seasonNumber": 1, "size": 10 * G,
                     "path": "/library/Show/e%d.mkv" % n} for n in (1, 2)]

        def delete_movie_file(self, ident):
            raise AssertionError("library file deleted")

        def delete_episode_file(self, ident):
            raise AssertionError("library file deleted")

    def grab(cfg, item, guid, indexer, episodes=None):
        x.grabs.append(guid)
        if item.startswith("movie-"):
            candidate = next(r for r in x.releases if r["guid"] == guid)
            x.queue.append(q(50 + len(x.grabs), candidate["title"], 0))
        else:
            for ep in episodes or []:
                n = int(ep["episode_id"])
                x.queue.append(q(50 + len(x.grabs) + n, ep["title"], 0, episode=n))
            if not episodes:
                candidate = next(r for r in x.releases if r["guid"] == guid)
                for n in (101, 102):
                    row = q(80 + n, candidate["title"], 0, episode=n)
                    row["downloadId"] = "pack-" + guid
                    x.queue.append(row)

    def q(ident, title="First.Film.2018.1080p.WEB-DL.x265-first", percent=0, episode=None):
        row = {"id": ident, "title": title, "downloadId": "dl-%d" % ident,
               "status": "downloading", "trackedDownloadState": "downloading",
               "size": 4 * G, "sizeleft": 4 * G * (1 - percent / 100.0),
               "outputPath": "/downloads/%d" % ident}
        if episode is None:
            row["movieId"] = 1
        else:
            row.update(seriesId=3, episodeId=episode)
        return row

    x.q = q
    monkeypatch.setattr(replace, "Radarr", Client)
    monkeypatch.setattr(replace, "Sonarr", Client)
    monkeypatch.setattr(library, "source_of", lambda cfg: "live")
    monkeypatch.setattr(library, "activate", lambda *a: activate())
    monkeypatch.setattr(library, "published_view", lambda *a: view)
    monkeypatch.setattr(replace, "_notify", lambda cfg, store, body, item="", title="": x.notices.append(body))
    monkeypatch.setattr(replace, "_grab_release", grab)
    monkeypatch.setattr(stalls, "dispatch", lambda cfg, store, item: stalls.process(cfg, store, item))
    stalls_replace = replace

    def activate():
        model.set_live(True)
        model.use_runtime(None, int(time.time()), view)

    activate()

    def job(item="movie-1", **kw):
        data = {"background": True, "state": "downloading", "title": "First Film",
                "at": int(clock.now), "guid": "first", "current_bytes": 20 * G,
                "release_bytes": 4 * G, "release_title": q(1)["title"],
                "efficient": True, "swap": False, "notified": True}
        data.update(kw)
        store.save_replace_job(item, data)

    x.job = job
    x.saved = lambda item="movie-1": store.replace_jobs()[item]
    x.advance = lambda item="movie-1": stalls_replace.advance_swap(cfg, store, item)
    x.releases = [rel("first", G), rel("second", 3 * G), rel("third", 4 * G), rel("fourth", 5 * G)]
    yield x
    model.clear_runtime()


def test_existing_zero_percent_job_uses_original_grab_time(e):
    grabbed = e.clock.now - 6 * H
    e.job(at=int(grabbed))
    e.queue = [e.q(1)]
    e.advance()
    job = e.saved()
    assert job["downloads"]["movie"]["grabbed_at"] == int(grabbed)
    assert job["download_status"]["progress"] == 0
    assert job["download_status"]["deadline"] == int(grabbed) + 24 * H
    e.clock.now = grabbed + 24 * H
    e.advance()
    assert not e.removed
    e.clock.now += 1
    e.advance()
    assert e.removed == [("/api/v3/queue/1", {
        "removeFromClient": "true", "blocklist": "true", "skipRedownload": "true"})]
    assert e.grabs == ["second"]
    job = e.saved()
    assert job["attempt"] == 2
    assert job["state"] == "downloading"
    assert job["downloads"]["movie"]["grabbed_at"] == e.clock.now
    assert job["downloads"]["movie"]["tried_guids"][:2] == ["first", "second"]


def test_progress_resets_48_hour_clock_and_completed_download_is_not_removed(e):
    e.job()
    e.queue = [e.q(1, percent=10)]
    e.advance()
    start = e.clock.now
    e.clock.now = start + 30 * H
    e.queue[0]["sizeleft"] = 2 * G
    e.advance()
    assert e.saved()["downloads"]["movie"]["progress_at"] == e.clock.now
    e.clock.now = start + 77 * H
    e.advance()
    assert not e.removed
    e.clock.now = start + 78 * H
    e.advance()
    assert len(e.removed) == 1
    assert e.grabs == ["second"]

    e.queue[0].update(status="completed", trackedDownloadState="importing", sizeleft=0)
    e.clock.now += 100 * H
    e.advance()
    assert len(e.removed) == 1


def test_blocklisted_and_previously_tried_releases_are_skipped(e):
    e.job()
    e.queue = [e.q(1)]
    blocked = rel("blocked", G + 1)
    e.blocklist = [{"sourceTitle": blocked["title"]}]
    e.releases = [
        rel("first", G), blocked,
        rel("rejected", G + 2, rejected="Release is blocklisted"),
        rel("foreign", G + 3, title="First.Film.2018.GERMAN.1080p.WEB-DL.x265-NTb"),
        rel("www", G + 4, title="www.UIndex.org - First Film 2018 1080p WEB-DL x265-ABC"),
        rel("second", 3 * G),
    ]
    e.clock.now += 25 * H
    e.advance()
    assert e.grabs == ["second"]
    e.clock.now += 25 * H
    e.advance()
    assert e.grabs == ["second", "www"]


def test_three_attempts_then_gave_up_notifies_and_can_retry(e, monkeypatch):
    e.job(state="failed", message=replace.MISSING_TITLE_MESSAGE)
    e.queue = [e.q(1)]
    # The first monitor pass recovers legacy failed jobs before applying the rule.
    from headroom import replace as r
    r._FAILED_CHECKED.clear()
    monkeypatch.setitem(r._queue_checked, "at", 0)
    e.clock.now += 25 * H
    r.check_background(e.cfg, e.store)
    assert e.grabs == ["second"]
    e.clock.now += 25 * H
    e.advance()
    assert e.grabs == ["second", "third"]
    e.clock.now += 25 * H
    e.advance()
    job = e.saved()
    assert len(e.removed) == 3
    assert e.grabs == ["second", "third"]
    assert job["state"] == "failed"
    assert job["message"] == "Gave up: no release finished downloading. Your current file was kept"
    assert e.notices == ["First Film · " + stalls.GAVE_UP]

    monkeypatch.setattr(replace.threading, "Thread", lambda *a, **k: SimpleNamespace(start=lambda: None))
    try:
        result = replace.start_background(e.cfg, e.store, ["movie-1"], efficient=True)
        assert result["queued"] == ["movie-1"]
        retry = e.saved()
        assert retry["state"] == "queued"
        assert "retry_previous" not in retry
    finally:
        with replace._BG_LOCK:
            replace._BG_QUEUE[:] = [i for i in replace._BG_QUEUE if i != "movie-1"]
            replace._BG_RUNNING["on"] = False


@pytest.mark.parametrize("failure", ["none", "delete"])
def test_no_alternative_or_failed_removal_keeps_library(e, failure):
    e.job()
    e.queue = [e.q(1)]
    e.releases = [rel("first", G)]
    e.delete_error = failure == "delete"
    e.clock.now += 25 * H
    for _ in range(3):
        e.advance()
        e.clock.now += 61
    assert not e.grabs
    job = e.saved()
    assert job["state"] == "failed"
    if failure == "none":
        assert job["message"] == stalls.GAVE_UP
    else:
        assert not e.removed
        assert len(e.queue) == 1


def test_library_path_and_already_imported_movie_are_never_removed(e):
    e.job()
    e.queue = [e.q(1)]
    e.queue[0]["outputPath"] = "/library/First Film/a.mkv"
    e.clock.now += 25 * H
    e.advance()
    assert not e.removed and not e.grabs
    assert e.saved()["state"] == "failed"

    e.job()
    e.queue = [e.q(1)]
    e.size = 3 * G
    e.advance()
    assert not e.removed and not e.grabs
    assert e.saved()["state"] == "grabbed"


def test_season_replaces_only_the_stalled_episode(e):
    e.job("season-3-1", release_title="Smaller episode releases", guid="episodes:first:101,first:102",
          episode_releases=[
              {"episode_id": 101, "guid": "first", "title": "Show.S01E01.old"},
              {"episode_id": 102, "guid": "other", "title": "Show.S01E02.old"}])
    e.queue = [e.q(1, "Show.S01E01.old", 0, episode=101),
               e.q(2, "Show.S01E02.old", 20, episode=102)]
    e.advance("season-3-1")
    assert set(e.saved("season-3-1")["downloads"]) == {"episode-101", "episode-102"}
    e.clock.now += 25 * H
    e.advance("season-3-1")
    assert [path for path, _ in e.removed] == ["/api/v3/queue/1"]
    assert e.grabs == ["episodes:second"] or e.grabs == ["second"]
    job = e.saved("season-3-1")
    assert job["state"] == "downloading"
    assert job["downloads"]["episode-101"]["attempt"] == 2
    assert job["downloads"]["episode-102"]["attempt"] == 1
    assert any(q["id"] == 2 for q in e.queue)


def test_stalled_shared_season_pack_is_removed_once(e):
    e.job("season-3-1", release_title="Show.S01.pack")
    a = e.q(1, "Show.S01.pack", 0, episode=101)
    b = e.q(2, "Show.S01.pack", 0, episode=102)
    a["downloadId"] = b["downloadId"] = "pack"
    e.queue = [a, b]
    e.clock.now += 25 * H
    e.advance("season-3-1")
    assert len(e.removed) == 1
    assert e.grabs == ["second"]
    job = e.saved("season-3-1")
    assert {t["attempt"] for t in job["downloads"].values()} == {2}


def test_stall_thresholds_are_configurable(e, tmp_path):
    p = tmp_path / "config.ini"
    p.write_text("[library]\nsource = fixture\n")
    cfg = load_config(str(p))
    assert (cfg.stall_start_hours, cfg.stall_progress_hours) == (24, 48)
    p.write_text("[library]\nsource = fixture\n[replace]\nstall_start_hours = 2\nstall_progress_hours = 6\n")
    cfg = load_config(str(p))
    assert (cfg.stall_start_hours, cfg.stall_progress_hours) == (2, 6)
    e.cfg.stall_start_hours = cfg.stall_start_hours
    e.cfg.stall_progress_hours = cfg.stall_progress_hours
    e.job()
    e.queue = [e.q(1)]
    e.clock.now += 3 * H
    e.advance()
    assert e.grabs == ["second"]
    p.write_text("[library]\nsource = fixture\n[replace]\nstall_start_hours = 0\n")
    with pytest.raises(ConfigError):
        load_config(str(p))


def test_manual_downloads_are_not_subject_to_background_rule(e):
    e.job(background=False)
    e.queue = [e.q(1)]
    e.clock.now += 100 * H
    e.advance()
    assert not e.removed and not e.grabs
