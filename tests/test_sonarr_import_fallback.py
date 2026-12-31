"""Sonarr downloads blocked as upgrades, and movies whose library file is missing."""

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from headroom import replace
from headroom.sonarr import Sonarr
from test_live_fixes_2 import env, ready  # noqa: F401
from test_swap_completion_and_import import blocked  # noqa: F401


ITEM = "season-151-5"
COMPLETED = [1, 2, 3, 6, 8]


@pytest.fixture
def tv(env, tmp_path, monkeypatch):
    lib = tmp_path / "tv" / "For All Mankind"
    lib.mkdir(parents=True)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    t = SimpleNamespace(env=env, lib=lib, episodes={}, files={}, sources={}, queue=[],
                        lookups=[], submissions=[], commands={}, mapped=True,
                        download_lookup=True, folder_lookup=True, extra=[])
    for n in range(1, 11):
        old = lib / ("For.All.Mankind.S05E%02d.avi" % n)
        old.write_bytes(b"original episode contents %02d" % n)
        fid = 500 + n
        t.files[fid] = {"id": fid, "seasonNumber": 5, "size": old.stat().st_size, "path": str(old)}
        t.episodes[1000 + n] = {"id": 1000 + n, "seriesId": 151, "seasonNumber": 5,
                                "episodeNumber": n, "episodeFileId": fid, "hasFile": True}
        folder = downloads / ("For.All.Mankind.S05E%02d.1080p" % n)
        folder.mkdir()
        source = folder / ("For.All.Mankind.S05E%02d.1080p.WEB-DL.mkv" % n)
        source.write_bytes(b"smaller %02d" % n)
        t.sources[n] = source
        if n in COMPLETED:
            t.queue.append({"id": n, "seriesId": 151, "episodeId": 1000 + n,
                            "status": "completed", "trackedDownloadState": "importBlocked",
                            "outputPath": str(folder), "downloadId": "download-%d" % n})
    t.queue.append({"id": 4, "seriesId": 151, "episodeId": 1004, "status": "downloading",
                    "downloadId": "download-4"})
    env.job(ITEM, current_bytes=sum(f["size"] for f in t.files.values()),
            individual_episodes=True, release_title="Smaller episode releases")

    def library_rows():
        return [{"path": f["path"], "size": f["size"], "rejections": []} for f in t.files.values()]

    def downloaded(folder, did=None):
        out = []
        for n, source in t.sources.items():
            if str(source.parent) != folder and str(source) != folder:
                continue
            row = {"path": str(source), "size": source.stat().st_size,
                   "quality": {"quality": {"name": "WEBDL-1080p"}},
                   "rejections": [{"reason": "Not an upgrade for existing episode file"}]}
            if t.mapped:
                row.update(series={"id": 151}, episodes=[dict(t.episodes[1000 + n])])
            else:
                row.update(series=None, episodes=[],
                           rejections=[{"reason": "Unknown Series"}])
            if did:
                row["downloadId"] = did
            out.append(row)
        return library_rows() + list(t.extra) + out

    class Tv(Sonarr):
        def __init__(self, *args, **kwargs):
            pass

        def queue(self):
            return list(t.queue)

        def series_one(self, sid):
            assert sid == 151
            return {"id": 151, "title": "For All Mankind", "path": str(lib)}

        def episodes(self, sid, include_file=False):
            assert sid == 151
            return copy.deepcopy(list(t.episodes.values()))

        def episode_files(self, sid):
            assert sid == 151
            return copy.deepcopy(list(t.files.values()))

        def get(self, path, query=None):
            if path.startswith("/api/v3/command/"):
                return {"status": t.commands[int(path.rsplit("/", 1)[1])]}
            assert path == "/api/v3/manualimport"
            # Sonarr v3 lists the existing series files whenever seriesId is given.
            if "seriesId" in query:
                return library_rows()
            t.lookups.append(dict(query))
            if query.get("downloadId"):
                if not t.download_lookup:
                    return library_rows()
                match = next(q for q in t.queue if q.get("downloadId") == query["downloadId"])
                assert query["folder"] == match["outputPath"]
                return downloaded(query["folder"], query["downloadId"])
            if not t.folder_lookup:
                return library_rows()
            return downloaded(query["folder"])

        def post(self, path, body, timeout=None):
            if body.get("name") == "DownloadedEpisodesScan":
                return {}
            assert path == "/api/v3/command"
            assert body["name"] == "ManualImport"
            for f in body["files"]:
                assert f["seriesId"] == 151
                for eid in f["episodeIds"]:
                    old = t.files.get(t.episodes[eid]["episodeFileId"])
                    assert old and Path(old["path"]).exists()
            command = 42 + len(t.submissions)
            t.commands[command] = "started"
            t.submissions.append(copy.deepcopy(body))
            return {"id": command}

        def delete_episode_file(self, fid):
            old = t.files[fid]
            n = next(ep["episodeNumber"] for ep in t.episodes.values()
                     if ep["id"] - 500 == fid)
            new = t.files[t.episodes[1000 + n]["episodeFileId"]]
            assert new["id"] != fid and Path(new["path"]).stat().st_size > 0
            env.deleted.append(fid)
            Path(old["path"]).unlink()
            del t.files[fid]

    monkeypatch.setattr(replace, "Sonarr", Tv)

    def finish(data=None):
        body = t.submissions[-1]
        for f in body["files"]:
            for eid in f["episodeIds"]:
                n = t.episodes[eid]["episodeNumber"]
                target = lib / ("For.All.Mankind.S05E%02d.mkv" % n)
                content = Path(f["path"]).read_bytes() if data is None else data
                target.write_bytes(content)
                fid = 800 + n
                t.files[fid] = {"id": fid, "seasonNumber": 5,
                                "size": len(content) or 1, "path": str(target)}
                t.episodes[eid]["episodeFileId"] = fid

    t.finish = finish
    t.Tv = Tv
    return t


@pytest.mark.parametrize("lookup", ["download", "folder", "single-file", "unmapped"])
def test_blocked_season_imports_each_episode_before_removing_its_old_file(tv, lookup):
    t, env = tv, tv.env
    if lookup in ("folder", "unmapped"):
        t.download_lookup = False
    if lookup == "unmapped":
        t.mapped = False
    if lookup == "single-file":
        for q in t.queue:
            if q.get("outputPath"):
                q["outputPath"] = str(t.sources[q["id"]])
    folder = t.queue[0]["outputPath"]
    sibling = Path(folder + "-other") / "For.All.Mankind.S05E10.mkv"
    sibling.parent.mkdir()
    sibling.write_bytes(b"other download")
    t.extra.append({"path": str(sibling), "size": sibling.stat().st_size,
                    "series": {"id": 151}, "episodes": [dict(t.episodes[1010])]})
    t.queue.insert(0, {"id": 99, "seriesId": 151, "episodeId": 1010, "seasonNumber": 4,
                       "status": "completed", "outputPath": folder, "downloadId": "other-season"})
    t.queue.insert(0, {"id": 98, "seriesId": 152, "episodeId": 1010, "seasonNumber": 5,
                       "status": "completed", "outputPath": folder, "downloadId": "other-series"})

    for index, n in enumerate(COMPLETED, 1):
        assert not replace.advance_swap(env.cfg, env.store, ITEM)
        assert len(t.submissions) == index
        body = t.submissions[-1]
        assert body["importMode"] == "move"
        assert len(body["files"]) == 1
        f = body["files"][0]
        assert f["path"] == str(t.sources[n])
        assert f["seriesId"] == 151
        assert f["episodeIds"] == [1000 + n]
        assert f["downloadId"] == "download-%d" % n
        old = Path(t.files[500 + n]["path"])
        assert old.exists() and 500 + n not in env.deleted

        # An asynchronous import is polled, not submitted again.
        assert not replace.advance_swap(env.cfg, env.store, ITEM)
        assert len(t.submissions) == index
        assert old.exists()

        t.finish()
        assert not replace.advance_swap(env.cfg, env.store, ITEM)
        assert not old.exists()
        assert env.deleted == [500 + e for e in COMPLETED[:index]]
        t.queue[:] = [q for q in t.queue if q.get("downloadId") != "download-%d" % n]

    for n in set(range(1, 11)) - set(COMPLETED):
        assert t.files[500 + n] and Path(t.files[500 + n]["path"]).exists()
    assert sibling.exists()
    job = env.store.replace_jobs()[ITEM]
    assert job["state"] == "downloading"
    assert not job.get("import_pending")
    assert len(job["season_imports"]) == len(COMPLETED)

    first = t.sources[1]
    first_folder = str(first) if lookup == "single-file" else str(first.parent)
    expected = [{"downloadId": "download-1", "folder": first_folder, "filterExistingFiles": "false"}]
    if lookup in ("folder", "unmapped"):
        expected.append({"folder": first_folder, "filterExistingFiles": "false"})
    assert t.lookups[:len(expected)] == expected
    assert all("seriesId" not in q for q in t.lookups)
    assert all(q.get("downloadId") not in ("other-season", "other-series", "download-4")
               for q in t.lookups)


@pytest.mark.parametrize("outcome", ["failed", "empty"])
def test_unconfirmed_sonarr_fallback_keeps_original_episode(tv, outcome):
    t, env = tv, tv.env
    assert not replace.advance_swap(env.cfg, env.store, ITEM)
    original = Path(t.files[501]["path"])
    if outcome == "empty":
        t.finish(b"")
    t.commands[42] = "failed"
    assert not replace.advance_swap(env.cfg, env.store, ITEM)
    assert original.exists()
    assert not env.deleted
    assert env.store.replace_jobs()[ITEM]["safe_import_failures"] == 1


@pytest.mark.parametrize("problem", ["series", "episode", "rejection"])
def test_sonarr_fallback_rejects_unsafe_downloads(tv, problem):
    t, env = tv, tv.env
    source = t.sources[1]
    row = {"path": str(source), "size": source.stat().st_size, "series": {"id": 151},
           "episodes": [dict(t.episodes[1001])],
           "rejections": [{"reason": "Not an upgrade for existing episode file"}]}
    if problem == "series":
        row["series"] = {"id": 152}
    elif problem == "episode":
        row["episodes"] = [dict(t.episodes[1010])]
    else:
        row["rejections"].append({"reason": "Invalid video file"})
    t.Tv.get = lambda self, path, query=None: (
        [{"path": t.files[501]["path"]}] if "seriesId" in (query or {}) else [row])

    assert replace.advance_swap(env.cfg, env.store, ITEM)
    assert env.store.replace_jobs()[ITEM]["state"] == "failed"
    assert not t.submissions and not env.deleted
    assert Path(t.files[501]["path"]).exists()


def test_sonarr_season_pack_falls_back_and_imports_all_its_episodes(tv, tmp_path):
    t, env = tv, tv.env
    pack = tmp_path / "pack"
    pack.mkdir()
    rows = []
    for n in (1, 2):
        source = pack / t.sources[n].name
        source.write_bytes(t.sources[n].read_bytes())
        rows.append({"path": str(source), "size": source.stat().st_size, "episodes": [],
                     "rejections": [{"reason": "Not an upgrade for existing episode file"}]})
    sample = pack / "For.All.Mankind.S05E01-sample.mkv"
    sample.write_bytes(b"sample")
    rows.append({"path": str(sample), "size": 6})
    t.queue[:] = [{"seriesId": 151, "seasonNumber": 5, "episodeId": 1000 + n,
                   "status": "completed", "trackedDownloadState": "importBlocked",
                   "outputPath": str(pack), "downloadId": "pack"} for n in (1, 2)]
    env.job(ITEM, current_bytes=sum(f["size"] for f in t.files.values()), release_title="Season pack")

    def get(self, path, query=None):
        if path.startswith("/api/v3/command/"):
            return {"status": "started"}
        if "seriesId" in query:
            return [{"path": f["path"]} for f in t.files.values()]
        t.lookups.append(dict(query))
        if "downloadId" in query:
            return []
        return rows

    t.Tv.get = get
    assert not replace.advance_swap(env.cfg, env.store, ITEM)
    assert [f["episodeIds"] for f in t.submissions[0]["files"]] == [[1001], [1002]]
    assert not env.deleted
    t.finish()
    assert replace.advance_swap(env.cfg, env.store, ITEM)
    assert env.deleted == [501, 502]
    assert env.store.replace_jobs()[ITEM]["state"] == "grabbed"


def test_unavailable_episode_does_not_block_other_completed_episodes(tv):
    t, env = tv, tv.env
    first = str(t.sources[1].parent)
    original = t.Tv.get

    def get(self, path, query=None):
        if path == "/api/v3/manualimport" and query.get("folder") == first:
            return [{"path": t.files[501]["path"]}]
        return original(self, path, query)

    t.Tv.get = get
    assert not replace.advance_swap(env.cfg, env.store, ITEM)
    assert len(t.submissions) == 1
    assert t.submissions[0]["files"][0]["episodeIds"] == [1002]
    assert not env.deleted


@pytest.mark.parametrize("mode", ["direct", "manual", "stale"])
def test_missing_movie_reports_restoration_and_imports_without_removal(blocked, mode, monkeypatch):
    b, env = blocked, blocked.env
    missing = {"hasFile": False, "path": str(b.old.parent), "movieFile": {}, "sizeOnDisk": 0}
    if mode == "stale":
        # Even stale metadata must not cause a removal when Radarr says there is no file.
        missing.update(movieFile=dict(b.old_file), sizeOnDisk=b.old_file["size"])
    env.movies[1] = dict(missing)
    env.sizes["movie-1"] = 0
    manager = replace.Radarr

    def no_delete(self, ident):
        raise AssertionError("There is no current file to remove")

    monkeypatch.setattr(manager, "delete_movie_file", no_delete)
    env.queues["movie-1"] = [{"movieId": 1, "status": "downloading", "downloadId": "wanted-download"}]
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    message = env.store.replace_jobs()["movie-1"]["message"]
    assert "No current file; this download will restore it" in message
    assert "still here" not in message

    env.queues["movie-1"] = [
        dict(ready(folder=str(b.source.parent), state="importPending"), downloadId="wanted-download")
    ]
    if mode == "direct":
        b.candidate["rejections"] = []
        env.manual[str(b.source.parent)] = [b.candidate]
        submitted = []

        def submit(self, files):
            submitted.extend(copy.deepcopy(files))
            b.finish()

        monkeypatch.setattr(manager, "manual_import_files", submit)
        assert replace.advance_swap(env.cfg, env.store, "movie-1")
        assert submitted[0]["path"] == str(b.source)
    else:
        env.manual[str(b.source.parent)] = [{"path": str(b.old), "rejections": []}]

        def submit(self, files):
            b.submissions.append(copy.deepcopy(files))
            return {"id": 42}

        monkeypatch.setattr(manager, "manual_import_files", submit)
        assert not replace.advance_swap(env.cfg, env.store, "movie-1")
        job = env.store.replace_jobs()["movie-1"]
        assert job["import_pending"]["old"] == []
        assert "No current file; this download will restore it" in job["message"]
        b.finish()
        assert replace.advance_swap(env.cfg, env.store, "movie-1")

    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "grabbed"
    assert b.new.read_bytes() == b"smaller movie"
    assert not env.deleted
    assert not job.get("import_pending")
