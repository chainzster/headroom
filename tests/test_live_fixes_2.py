import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from headroom import fixes, library, replace
from headroom.preview import model
from headroom.servarr import ServiceError
from headroom.storage import Store

G = 1024 ** 3
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = SimpleNamespace(base_url="/headroom", library_source="live", origin="",
                          radarr_url="http://radarr", radarr_api_key="r",
                          sonarr_url="http://sonarr", sonarr_api_key="s", tr_enabled=False)
    store = Store(tmp_path / "headroom.db")
    e = SimpleNamespace(cfg=cfg, store=store, sizes={}, movies={}, queues={}, manual={},
                        imports=[], deleted=[], grabs=[], imported_during_error=False,
                        manual_calls=[], activations=0)
    view = {"entries": [
        {"id": "movie-1", "kind": "movie", "title": "First Film", "bytes": 20 * G},
        {"id": "movie-2", "kind": "movie", "title": "Second Film", "bytes": 20 * G},
        {"id": "show-3", "kind": "show", "title": "Show", "bytes": 20 * G,
         "seasons": [{"id": "season-3-1", "bytes": 20 * G}]},
    ]}

    def activate(cfg, store=None):
        e.activations += 1
        model.set_live(True)
        model.use_runtime(None, int(time.time()), view)
        return "live"

    class Manager:
        def __init__(self, *args, **kwargs):
            pass

        def movie(self, ident):
            if ident in e.movies and e.movies[ident] is None:
                raise ServiceError("Radarr", "Not found", 404)
            size = e.sizes.get("movie-%d" % ident, 20 * G)
            return {"id": ident, "title": "First Film", "path": "/library/First Film",
                    "originalLanguage": {"name": "English"},
                    "movieFile": {"id": ident, "size": size, "path": "/library/First Film/current.mkv"},
                    **(e.movies.get(ident) or {})}

        def queue(self):
            return [row for rows in e.queues.values() for row in rows]

        def manual_import(self, folder, ident):
            e.manual_calls.append(folder)
            value = e.manual.get(folder, [])
            if callable(value):
                return value()
            return value

        def manual_import_files(self, files):
            e.imports.extend(files)

        def downloaded_movies_scan(self):
            pass

        def downloaded_episodes_scan(self):
            pass

        def delete_movie_file(self, ident):
            e.deleted.append(ident)

        def releases(self, *args, **kwargs):
            return e.releases

        def quality_profiles(self):
            return getattr(e, "profiles", [])

        def series_one(self, ident):
            return {"title": "Show"}

    monkeypatch.setattr(replace, "Radarr", Manager)
    monkeypatch.setattr(replace, "Sonarr", Manager)
    monkeypatch.setattr(library, "source_of", lambda cfg: "live")
    monkeypatch.setattr(library, "activate", activate)
    monkeypatch.setattr(library, "published_view", lambda store: view)
    monkeypatch.setattr(replace, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(replace, "_grab_release", lambda *a, **k: e.grabs.append(a))
    monkeypatch.setitem(replace._queue_checked, "at", 0)
    replace._FAILED_CHECKED.clear()

    def job(item="movie-1", **fields):
        data = {"background": True, "state": "downloading", "title": item, "at": int(time.time()),
                "guid": "release-" + item, "current_bytes": 20 * G, "release_bytes": 4 * G,
                "release_title": "First.Film.2018.1080p.x265-NTb", "notified": True}
        data.update(fields)
        store.save_replace_job(item, data)
        return data

    e.job = job
    activate(cfg, store)
    yield e
    model.clear_runtime()


def poll(e):
    replace._queue_checked["at"] = 0
    library.activate(e.cfg, e.store)
    replace.check_background(e.cfg, e.store)
    return e.store.replace_jobs()


def ready(movie=1, folder="/downloads/release", state="importPending"):
    return {"movieId": movie, "status": "completed", "trackedDownloadState": state, "outputPath": folder}


def test_completed_swap_does_not_clear_library_for_following_jobs(env):
    env.job("movie-1")
    env.job("movie-2")
    env.sizes["movie-1"] = 4 * G
    env.queues["movie-2"] = [{"movieId": 2, "status": "downloading"}]
    jobs = poll(env)
    assert jobs["movie-1"]["state"] == "grabbed"
    assert jobs["movie-2"]["state"] == "downloading"
    assert jobs["movie-2"]["message"].startswith("Waiting for the smaller download")

    # Direct calls in a cleared thread also reload the saved library.
    model.clear_runtime()
    replace.advance_swap(env.cfg, env.store, "movie-2")
    assert env.store.replace_jobs()["movie-2"]["state"] == "downloading"


def test_only_manager_confirms_a_missing_title(env):
    env.job("movie-99")
    env.queues["movie-99"] = [{"movieId": 99, "status": "downloading"}]
    replace.advance_swap(env.cfg, env.store, "movie-99")
    assert env.store.replace_jobs()["movie-99"]["state"] == "downloading"
    env.movies[99] = None
    assert replace.advance_swap(env.cfg, env.store, "movie-99")
    assert env.store.replace_jobs()["movie-99"]["message"] == replace.MISSING_TITLE_MESSAGE


def test_monitor_reconciles_saved_failures_with_actual_files(env):
    env.job("movie-1", state="failed", message="The replacement could not be imported.", dismissed=True)
    env.job("movie-2", state="failed", message=replace.MISSING_TITLE_MESSAGE)
    env.job("movie-4", state="failed", message="The download failed. The current file was left in place.")
    env.job("movie-5", state="failed", message="An unrelated failure")
    env.sizes["movie-1"] = 4 * G
    env.sizes["movie-5"] = 9 * G  # A different file, not the grabbed release.
    env.queues["movie-2"] = [{"movieId": 2, "status": "downloading"}]
    jobs = poll(env)
    assert jobs["movie-1"]["state"] == "grabbed"
    assert jobs["movie-1"]["new_bytes"] == 4 * G
    assert not jobs["movie-1"]["dismissed"]
    assert jobs["movie-2"]["state"] == "downloading"
    assert jobs["movie-4"]["state"] == "failed"
    assert jobs["movie-5"]["state"] == "failed"
    assert not env.grabs and not env.deleted


def test_reconciliation_retries_after_temporary_manager_error(env, monkeypatch):
    env.job(state="failed", message=replace.MISSING_TITLE_MESSAGE)
    original = replace._current_bytes

    def unavailable(*args):
        raise ServiceError("Radarr", "Temporarily unavailable", 503)

    monkeypatch.setattr(replace, "_current_bytes", unavailable)
    replace._recover_failed_jobs(env.cfg, env.store)
    assert env.store.replace_jobs()["movie-1"]["state"] == "failed"
    monkeypatch.setattr(replace, "_current_bytes", original)
    env.sizes["movie-1"] = 4 * G
    replace._recover_failed_jobs(env.cfg, env.store)
    assert env.store.replace_jobs()["movie-1"]["state"] == "grabbed"


@pytest.mark.parametrize("completed", [False, True])
def test_retry_resumes_existing_download_without_another_grab(env, completed):
    previous = env.job(state="failed", message=replace.MISSING_TITLE_MESSAGE, dismissed=True)
    env.queues["movie-1"] = [{"movieId": 1, "status": "downloading"}]
    env.job(state="queued", guid="", retry_previous=previous)
    if completed:
        env.sizes["movie-1"] = 4 * G
    replace._bg_one(env.cfg, env.store, "movie-1")
    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == ("grabbed" if completed else "downloading")
    assert not job.get("dismissed")
    assert not env.grabs


def test_sync_clears_stale_failure_but_keeps_retry_details(env):
    env.job(state="failed", message="The download failed. The current file was left in place.")
    replace.clear_stale_failures(env.store)
    job = env.store.replace_jobs()["movie-1"]
    assert job["dismissed"] is True
    assert job["guid"] == "release-movie-1"


def test_import_race_rechecks_library_before_reporting_failure(env):
    env.job()
    env.queues["movie-1"] = [ready()]

    def race():
        env.sizes["movie-1"] = 4 * G
        raise ServiceError("Radarr", "Radarr returned HTTP 500: File doesn't exist: "
                           "/library/First Film/www.UIndex.org - First Film NORDiC.mkv", 500)

    env.manual["/downloads/release"] = race
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "grabbed"
    assert job["new_bytes"] == 4 * G
    assert not env.deleted and not env.imports


def test_transient_import_error_is_retried_and_automatic_import_is_awaited(env):
    env.job()
    env.queues["movie-1"] = [ready(state="importing")]
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    assert env.manual_calls == []

    env.queues["movie-1"] = [ready()]

    def missing():
        raise ServiceError("Radarr", "File doesn't exist: /library/First Film/old.mkv", 500)

    env.manual["/downloads/release"] = missing
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    assert env.store.replace_jobs()["movie-1"]["state"] == "downloading"
    env.manual["/downloads/release"] = [
        {"path": "/library/First Film/old.mkv", "rejections": []},
        {"path": "/downloads/release/Sample/release-sample.mkv", "rejections": []},
        {"path": "/downloads/release/video/First.Film.mkv", "rejections": []},
    ]
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    assert [f["path"] for f in env.imports] == ["/downloads/release/video/First.Film.mkv"]
    assert not env.deleted


def test_import_never_uses_or_deletes_for_files_outside_download(env):
    env.job()
    env.queues["movie-1"] = [ready()]
    env.manual["/downloads/release"] = [
        {"path": "/library/First Film/old.mkv",
         "rejections": [{"reason": "Not an upgrade for existing movie file"}]}]
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    assert not env.imports and not env.deleted


def _release(guid, title, size=4 * G, languages=None):
    row = {"guid": guid, "indexerId": 1, "title": title, "size": size, "seeders": 10,
           "videoCodec": "x265", "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}}
    if languages is not None:
        row["languages"] = [{"name": name} for name in languages]
    return row


@pytest.mark.parametrize("title", [
    "First.Film.2018.NORDiC.1080p.WEB-DL.x265-NTb",
    "First.Film.2018.DUBBED.1080p.WEB-DL.x265-NTb",
    "First.Film.2018.MULTi.1080p.WEB-DL.x265-NTb",
    "First.Film.2018.ITA.1080p.WEB-DL.x265-NTb",
    "First.Film.2018.GERMAN.1080p.WEB-DL.x265-NTb",
    "First.Film.2018.FRENCH.1080p.ENG.SUBS.x265-NTb",
])
def test_foreign_and_dubbed_releases_are_rejected(env, title):
    env.releases = [_release("foreign", title, 2 * G, ["English"]),
                    _release("english", "First.Film.2018.1080p.WEB-DL.x265-NTb")]
    found = replace.search(env.cfg, "movie-1", efficient=True)
    assert [r["guid"] for r in found["releases"]] == ["english"]


def test_original_and_profile_languages_are_allowed(env):
    env.movies[1] = {"originalLanguage": {"name": "French"}, "qualityProfileId": 2}
    env.profiles = [{"id": 2, "language": {"name": "English"}}]
    env.releases = [
        _release("fr", "First.Film.2018.FRENCH.1080p.x265-NTb"),
        _release("en", "First.Film.2018.MULTi.ENG.1080p.x265-NTb"),
        _release("de", "First.Film.2018.GERMAN.1080p.x265-NTb"),
        _release("metadata", "First.Film.2018.1080p.x265-Other", languages=["Italian"]),
    ]
    found = replace.search(env.cfg, "movie-1", efficient=True)
    assert {r["guid"] for r in found["releases"]} == {"fr", "en"}

    env.profiles = [{"id": 2, "language": {"name": "Original"}}]
    found = replace.search(env.cfg, "movie-1", efficient=True)
    assert [r["guid"] for r in found["releases"]] == ["fr"]
    assert replace._LANGUAGE_CONTEXT.get() is None


def test_clean_reputable_releases_rank_above_site_prefixed_names(env):
    env.releases = [
        _release("junk", "www.UIndex.org - First Film 2018 1080p x265-NTb", 2 * G),
        _release("other", "First.Film.2018.1080p.x265-Unknown", 3 * G),
        _release("good", "First.Film.2018.1080p.x265-NTb", 4 * G),
    ]
    found = replace.search(env.cfg, "movie-1", efficient=True)
    assert [r["guid"] for r in found["releases"]] == ["good", "other", "junk"]
    assert found["releases"][0]["recommended"]


def test_season_downloads_without_queue_season_numbers_replace_only_matching_episode(env, monkeypatch):
    files = [
        {"id": 11, "seasonNumber": 1, "size": 10 * G, "path": "/tv/s01e01.mkv"},
        {"id": 12, "seasonNumber": 1, "size": 10 * G, "path": "/tv/s01e02.mkv"},
    ]
    queue = [
        {"seriesId": 3, "episodeId": 101, "status": "completed",
         "trackedDownloadState": "importPending", "outputPath": "/downloads/e01.mkv"},
        {"seriesId": 3, "episodeId": 102, "status": "downloading"},
    ]

    class Tv:
        def __init__(self, *a, **k):
            pass

        def queue(self):
            return queue

        def episodes(self, ident, include_file=False):
            return [{"id": 101, "seasonNumber": 1, "episodeFileId": 13 if env.imports else 11},
                    {"id": 102, "seasonNumber": 1, "episodeFileId": 12}]

        def episode_files(self, ident):
            return list(files)

        def manual_import(self, folder, ident):
            deleted = 11 in env.deleted
            return [{"path": folder, "episodes": [{"id": 101}],
                     "rejections": [] if deleted else [{"reason": "Not an upgrade for existing episode file"}]}]

        def delete_episode_file(self, ident):
            env.deleted.append(ident)
            files[:] = [f for f in files if f["id"] != ident]

        def manual_import_files(self, rows):
            assert env.deleted == []
            env.imports.extend(rows)
            files.append({"id": 13, "seasonNumber": 1, "size": 2 * G, "path": "/tv/new.mkv"})

    monkeypatch.setattr(replace, "Sonarr", Tv)
    env.job("season-3-1", release_title="Smaller episode releases")
    assert not replace.advance_swap(env.cfg, env.store, "season-3-1")
    assert env.deleted == [11]
    assert {f["id"] for f in files} == {12, 13}
    assert env.store.replace_jobs()["season-3-1"]["state"] == "downloading"


@pytest.mark.parametrize("version", [3, 4, "empty"])
def test_add_series_sets_language_profile_for_sonarr_version(env, monkeypatch, version):
    added = []

    class Tv:
        def __init__(self, *a, **k):
            pass

        def lookup(self, term):
            return [{"id": 0, "title": "Cesar Millan", "tvdbId": 123, "languageProfileId": 0}]

        def series(self):
            if version == "empty":
                return []
            return [{"tvdbId": 1, "languageProfileId": 2, "qualityProfileId": 6,
                     "rootFolderPath": "/tv/"}] * 2 + [
                    {"tvdbId": 2, "languageProfileId": 1, "qualityProfileId": 1,
                     "rootFolderPath": "/other"}]

        def language_profiles(self):
            if version == 4:
                raise ServiceError("Sonarr", "Not found", 404)
            return [{"id": 1, "name": "English"}, {"id": 2, "name": "Original"}]

        def quality_profiles(self):
            return [{"id": 1}, {"id": 6}]

        def root_folders(self):
            return [{"path": "/tv/"}, {"path": "/other/"}]

        def add_series(self, body):
            if version in (3, "empty") and body.get("languageProfileId") not in (1, 2):
                raise ServiceError("Sonarr", "Language profile does not exist", 400)
            added.append(body)
            return {"id": 55}

    monkeypatch.setattr(fixes, "Sonarr", Tv)
    assert fixes._add_series(env.cfg, {"tvdb_id": 123, "title": "Cesar Millan"}) == 55
    body = added[0]
    assert "id" not in body
    assert body["tvdbId"] == 123
    assert body["rootFolderPath"] == "/tv/"
    assert body["seasonFolder"] is True
    assert body["addOptions"]["searchForMissingEpisodes"] is False
    if version == 4:
        assert "languageProfileId" not in body
    else:
        assert body["languageProfileId"] == (1 if version == "empty" else 2)
    assert body["qualityProfileId"] == (1 if version == "empty" else 6)


def test_completed_swap_is_removed_from_candidate_lists(env):
    env.job(state="grabbed", new_bytes=4 * G)
    jobs = env.store.replace_jobs()
    assert replace.stale_completed({"id": "movie-1", "bytes": 20 * G}, jobs)
    assert replace.stale_completed({"id": "movie-1", "bytes": 4 * G}, jobs)


def test_swap_status_layout_is_separate_wrapping_row_and_page_cannot_scroll_sideways():
    css = (ROOT / "headroom/static/preview/preview.css").read_text()
    js = (ROOT / "headroom/static/preview/preview.js").read_text()
    base = (ROOT / "headroom/templates/preview/base.html").read_text()
    rules = css[css.index("/* Keep swap status separate"):]
    assert "grid-column: 1 / -1;" in rules
    assert "white-space: normal;" in rules
    assert "overflow-wrap: anywhere;" in rules
    assert "overflow-x: clip;" in rules
    assert ".swap-pill" not in css
    assert 'mark.className = "swap-inline swap-row-status";' in js
    assert "job.dismissed" in js
    assert "data-swap-pill" not in base
    for name in ("look.html", "oversized.html"):
        template = (ROOT / "headroom/templates/preview" / name).read_text()
        assert "data-swap-candidate" in template
