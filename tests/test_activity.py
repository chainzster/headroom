"""Tests for the Activity page, Overview in-progress tile, and reclaim/fix summaries."""

from __future__ import annotations

import json
import stat
import textwrap
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

from headroom import activity, fixes, library, removal
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.storage import Store

FAKE_QUOTA = """#!/bin/sh
cat <<'OUT'
Disk quotas for user test (uid 1000):
     Filesystem   space   quota   limit   grace   files   quota   limit   grace
      /dev/sda1    850G   1000G   1000G            10       0       0
OUT
"""

G = 1024 ** 3


def _make_app(tmp_path, *, auth=False, live=False):
    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    conf = tmp_path / "config.ini"
    extra = ""
    if auth:
        pw_hash = generate_password_hash("test-secret-pw")
        extra += f"\n[auth]\nusername = admin\npassword_hash = {pw_hash}\n"
    if live:
        extra += "\n[tautulli]\nurl = http://tautulli.local\napi_key = tkey\n"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        base_url = /headroom
        [monitor]
        quota_command = {script}
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / "data"}
    """) + extra)
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    mon = Monitor(cfg, store)
    app = create_app(cfg, store, mon)
    return app, cfg, store, mon


def test_reclaim_log_persistence_and_fixture_logging(tmp_path):
    _app, cfg, store, _mon = _make_app(tmp_path)
    try:
        store.add_reclaim_log({"id": "m-1", "title": "Alpha", "kind": "movie", "bytes": 5 * G, "action": "radarr", "ts": 100})
        store.add_reclaim_log({"id": "m-2", "title": "Beta", "kind": "show", "bytes": 12 * G, "action": "sonarr_seasons", "seasons": 2, "ts": 200})
        rows = store.reclaim_log()
        assert [r["title"] for r in rows] == ["Beta", "Alpha"]
        assert len(store.reclaim_log(limit=1)) == 1
        assert len(store.reclaim_log(limit=None)) == 2

        removal.reset_fixture_removed()
        try:
            res = removal.execute(cfg, [{"id": "movie-101", "seasons": []}], store)
            assert res["ok"] is True
            flog = removal.fixture_reclaim_log()
            assert len(flog) == 1
            assert flog[0]["bytes"] == res["bytes"]
            assert flog[0]["id"] == "movie-101"
        finally:
            removal.reset_fixture_removed()
    finally:
        store.close()


def test_activity_snapshot_aggregates_running_and_summary(tmp_path):
    _app, cfg, store, mon = _make_app(tmp_path)
    try:
        # Completed swaps (1 movie + 1 season)
        store.save_replace_job("movie-1", {
            "state": "grabbed",
            "title": "Compact Film",
            "current_bytes": 10 * G,
            "new_bytes": 2 * G,
            "saved_bytes": 8 * G,
            "message": "Swapped · saved 8.0 GB",
            "at": 500,
        })
        store.save_replace_job("season-2-1", {
            "state": "grabbed",
            "title": "Compact Show S1",
            "current_bytes": 20 * G,
            "new_bytes": 5 * G,
            "saved_bytes": 15 * G,
            "message": "Swapped · saved 15.0 GB",
            "at": 600,
        })
        # Active swap (downloading) and queued swap
        store.save_replace_job("movie-3", {
            "state": "downloading",
            "background": True,
            "efficient": True,
            "title": "Star Wars: The Last Jedi",
            "current_bytes": 7 * G,
            "saved_bytes": 6 * G,
            "download_status": {"progress": 42.6, "attempt": 1, "max_attempts": 3},
            "at": 700,
        })
        store.save_replace_job("movie-4", {
            "state": "queued",
            "background": True,
            "efficient": False,
            "title": "Queued Movie",
            "saved_bytes": 3 * G,
            "at": 701,
        })
        # Failed non-dismissed swap
        store.save_replace_job("movie-5", {
            "state": "failed",
            "background": True,
            "title": "Failed Swap",
            "message": "Timed out",
            "at": 650,
        })
        # Reclaimed deletion
        store.add_reclaim_log({
            "id": "movie-9",
            "title": "Old Film",
            "kind": "movie",
            "bytes": 4 * G,
            "action": "radarr",
            "ts": 620,
        })
        # Fix log: item A failed then fixed (should count as Fixed, NOT attention);
        # item B fixed twice (unique count = 1); item C still failed.
        store.add_fix_log({"id": "fix-a", "group": "missing_plex", "title": "Fix A", "status": "Failed", "detail": "old err", "ts": 100})
        store.add_fix_log({"id": "fix-a", "group": "missing_plex", "title": "Fix A", "status": "Fixed", "detail": "Plex found the file.", "ts": 200})
        store.add_fix_log({"id": "fix-b", "group": "missing_radarr", "title": "Fix B", "status": "Fixed", "detail": "Radarr has the file.", "ts": 210})
        store.add_fix_log({"id": "fix-b", "group": "missing_radarr", "title": "Fix B", "status": "Fixed", "detail": "Radarr has the file.", "ts": 220})
        store.add_fix_log({"id": "fix-c", "group": "not_in_radarr", "title": "Fix C", "status": "Needs attention", "detail": "No match", "ts": 230})

        mon.scanning = True
        fake_fix_job = {"running": True, "done": 1, "total": 3, "current": "Weapons"}
        with patch.object(fixes, "job_status", return_value=fake_fix_job), \
             patch.object(library, "sync_status", return_value={"live": True, "running": True}):
            snap = activity.snapshot(cfg, store, mon, mode="live", state="ready")

        # 5 running: fix job, downloading swap, queued swap, library sync, directory scan
        assert snap["in_progress_count"] == 5
        kinds = [item["kind"] for item in snap["in_progress"]]
        assert kinds == ["fix", "swap", "swap", "sync", "scan"]
        dl_item = next(it for it in snap["in_progress"] if it["id"] == "movie-3")
        assert dl_item["progress_pct"] == 43
        assert dl_item["href_kind"] == "older"
        assert "Downloading · 43%" in dl_item["detail"]

        s = snap["summary"]
        assert s["swap_saved_bytes"] == 23 * G
        assert s["deleted_bytes"] == 4 * G
        assert s["space_saved_bytes"] == 27 * G
        assert s["swapped_count"] == 2
        assert s["deleted_count"] == 1
        assert s["reclaimed_count"] == 3
        assert s["fixed_count"] == 2
        assert s["fixed_runs_count"] == 3
        assert s["fixed_by_group"] == {"missing_plex": 1, "missing_radarr": 1}
        assert s["in_progress_saving_bytes"] == 9 * G

        assert [r["id"] for r in snap["fix_attention"]] == ["fix-c"]
        assert [r["id"] for r in snap["swap_attention"]] == ["movie-5"]
        assert snap["attention_count"] == 2
        assert "5 tasks in progress" in snap["overview_headline"]
    finally:
        store.close()


def test_activity_nav_overview_tile_and_escaping(tmp_path):
    app, _cfg, store, _mon = _make_app(tmp_path)
    client = app.test_client()
    try:
        # When idle: nav link exists, badge hidden, overview top tile hidden.
        ov_idle = client.get("/headroom/?_full=1").data.decode("utf-8")
        assert 'href="/headroom/activity"' in ov_idle
        assert "data-overview-activity hidden" in ov_idle
        assert "data-activity-nav-count hidden" in ov_idle
        assert ov_idle.index("data-overview-activity") < ov_idle.index('class="overview-layout"')

        act_idle = client.get("/headroom/activity?_full=1").data.decode("utf-8")
        assert "Nothing in progress" in act_idle
        assert "Space saved" in act_idle

        # Seed active swap & XSS title
        store.save_replace_job("movie-77", {
            "state": "downloading",
            "background": True,
            "efficient": True,
            "title": "<script>alert(1)</script> Show",
            "saved_bytes": 5 * G,
            "download_status": {"progress": 55},
        })
        store.add_fix_log({
            "id": "fix-xss",
            "group": "missing_plex",
            "title": "<b>Bold</b> Film",
            "status": "Fixed",
            "detail": "Plex found the file.",
            "ts": 1000,
        })

        ov_busy = client.get("/headroom/?_full=1").data.decode("utf-8")
        assert "data-overview-activity hidden" not in ov_busy
        assert "data-activity-nav-count hidden" not in ov_busy
        assert "<script>alert(1)</script>" not in ov_busy
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in ov_busy

        act_busy = client.get("/headroom/activity?_full=1").data.decode("utf-8")
        assert "<script>alert(1)</script>" not in act_busy
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in act_busy
        assert "<b>Bold</b>" not in act_busy
        assert "&lt;b&gt;Bold&lt;/b&gt;" in act_busy
        assert "55%" in act_busy

        api = client.get("/headroom/api/activity")
        assert api.status_code == 200
        payload = json.loads(api.data)
        assert payload["in_progress_count"] == 1
        assert payload["summary"]["fixed_count"] == 1

        # Loading shell serves skeleton for browser navigation
        skel = client.get("/headroom/activity", headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"})
        assert skel.status_code == 200
        assert b"data-skeleton" in skel.data
    finally:
        store.close()


def test_activity_requires_auth_when_enabled(tmp_path):
    app, _cfg, store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    try:
        r_page = client.get("/headroom/activity", follow_redirects=False)
        assert r_page.status_code == 302
        assert "/headroom/login" in r_page.headers.get("Location", "")
        r_api = client.get("/headroom/api/activity")
        assert r_api.status_code == 401
    finally:
        store.close()


def test_store_wal_pragmas_and_background_checkpoint(tmp_path):
    import time

    store = Store(tmp_path / "data" / "headroom.db")
    try:
        with store._connect() as db:
            assert db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
            assert db.execute("PRAGMA journal_size_limit").fetchone()[0] == 16777216

        # Multi-MB payload write + device creation should stay fast and not hold _lock for checkpointing.
        big_payload = {"blob": "x" * (4 * 1024 * 1024)}
        t0 = time.monotonic()
        with patch.object(store, "_schedule_checkpoint", wraps=store._schedule_checkpoint) as sched:
            store.save_library_state(payloads=big_payload)
            dev = store.create_device("hash-1", "Test Browser", "pytest-agent", "127.0.0.1")
            elapsed = time.monotonic() - t0
            assert sched.call_count >= 1
        assert dev["name"] == "Test Browser"
        assert store.get_device_by_token_hash("hash-1") is not None
        assert elapsed < 5.0

        # Let background checkpoint thread run/finish if still active, then verify clean close.
        t_ckpt = store._ckpt_thread
        if t_ckpt is not None:
            t_ckpt.join(timeout=5.0)
            assert not t_ckpt.is_alive()

        # Verify save_scan, replace_history, add_history, and replace_item_watch also trigger scheduling.
        with patch.object(store, "_schedule_checkpoint") as sched:
            store.save_scan(str(tmp_path), 100, [], 0.1)
            store.replace_history([{"id": 1, "date": 100}])
            store.add_history([{"id": 2, "date": 101}])
            store.replace_item_watch({"movie-1": []})
            assert sched.call_count == 4
    finally:
        store.close()
    assert store._closed is True
    assert store._ckpt_thread is None or not store._ckpt_thread.is_alive()


def test_activity_full_log_includes_all_outcomes_and_dismissed_without_cap(tmp_path):
    app, cfg, store, _mon = _make_app(tmp_path)
    client = app.test_client()
    try:
        # Seed 50 mixed entries (> old 40 cap): 20 swapped, 15 deleted, 8 failed (incl dismissed), 7 skipped (incl dismissed)
        for i in range(20):
            store.save_replace_job(f"movie-sw-{i}", {
                "state": "grabbed",
                "title": f"Swapped Film {i}",
                "current_bytes": 10 * G,
                "new_bytes": 4 * G,
                "saved_bytes": 6 * G,
                "message": "Swapped · saved 6.0 GB",
                "at": 1000 + i,
            })
        for i in range(15):
            store.add_reclaim_log({
                "id": f"movie-del-{i}",
                "title": f"Deleted Film {i}",
                "kind": "movie",
                "bytes": 2 * G,
                "action": "radarr",
                "ts": 2000 + i,
            })
        for i in range(8):
            store.save_replace_job(f"movie-fail-{i}", {
                "state": "failed",
                "background": True,
                "title": f"Failed Film {i}",
                "message": "The download failed. The current file was left in place.",
                "dismissed": i < 4,
                "at": 3000 + i,
            })
        for i in range(7):
            store.save_replace_job(f"movie-skip-{i}", {
                "state": "no_release",
                "background": True,
                "title": f"Skipped Film {i}",
                "message": "No smaller release found",
                "dismissed": i < 3,
                "at": 4000 + i,
            })

        snap = activity.snapshot(cfg, store, mode="live", state="ready")
        s = snap["summary"]
        assert s["swapped_count"] == 20
        assert s["deleted_count"] == 15
        assert s["reclaimed_count"] == 35
        assert s["failed_swap_count"] == 8
        assert s["skipped_swap_count"] == 7
        assert s["not_swapped_count"] == 15
        assert s["history_count"] == 50
        assert len(snap["reclaimed_recent"]) == 50
        assert s["space_saved_bytes"] == (20 * 6 * G) + (15 * 2 * G)

        # Verify page renders filter tabs, all 50 clickable detail rows, and no duplicate swap_attention under Fixed.
        html = client.get("/headroom/activity?_full=1").data.decode("utf-8")
        assert "data-activity-filter" in html
        assert 'data-filter="not_swapped"' in html
        assert "50 entries" in html
        assert "/headroom/activity/swap/movie-sw-0" in html
        assert "/headroom/activity/swap/movie-fail-0" in html  # dismissed still shown!
        assert "/headroom/activity/swap/movie-skip-0" in html  # dismissed still shown!
        assert "/headroom/activity/delete/" in html
        assert "Needs attention" not in html
    finally:
        store.close()


def test_activity_detail_views_redaction_and_errors(tmp_path):
    app, cfg, store, _mon = _make_app(tmp_path)
    client = app.test_client()
    try:
        # 1. Legacy completed swap (no recorded services -> Plex honestly marked Not recorded)
        store.save_replace_job("movie-leg", {
            "state": "grabbed",
            "background": True,
            "efficient": True,
            "swap": False,
            "title": "Legacy Movie",
            "current_bytes": 14 * G,
            "new_bytes": 4 * G,
            "saved_bytes": 10 * G,
            "release_title": "Legacy.Movie.2024.1080p.WEB-DL.DDP5.1.H.265-NTb",
            "message": "Swapped · saved 10.0 GB",
            "at": 1700000000,
            "finished_at": 1700000600,
        })
        # 2. Modern completed swap WITH services recorded & magnet containing secret passkey + XSS title
        magnet = (
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
            "&dn=%3Cscript%3Ealert(1)%3C%2Fscript%3E.2025.2160p.HEVC.DV.Atmos-FLUX"
            "&tr=https%3A%2F%2Ftracker.example%2Fannounce%3Fpasskey%3DSUPERSECRET999"
        )
        store.save_replace_job("movie-sec", {
            "state": "grabbed",
            "background": True,
            "swap": True,
            "title": "<script>alert(1)</script> Secret Film",
            "current_bytes": 25 * G,
            "new_bytes": 10 * G,
            "saved_bytes": 15 * G,
            "guid": magnet,
            "release_title": "Secret.Film.2025.2160p.WEB-DL.HEVC.DV.Atmos-FLUX",
            "release_indexer": "ProwlarrIndexer",
            "release_cf_score": 1200,
            "release_seeders": 42,
            "services": {
                "radarr": {"status": "updated", "detail": "Imported replacement and removed old file", "ts": 1700001100},
                "plex": {"status": "updated", "detail": "Library refreshed and stale entries emptied", "ts": 1700001120},
                "headroom": {"status": "updated", "detail": "Library cache updated", "ts": 1700001105},
            },
            "at": 1700001000,
            "finished_at": 1700001100,
        })
        # 3. Skipped (no_release) swap with quality guardrail reason
        store.save_replace_job("movie-skip", {
            "state": "no_release",
            "background": True,
            "efficient": True,
            "title": "Quality Protected Film",
            "current_bytes": 8 * G,
            "message": "Only low-bitrate releases available",
            "search_summary": {
                "candidates_total": 12,
                "smaller_count": 3,
                "rejected_reasons": ["Only low-bitrate releases available"],
                "best_rejected_title": "Quality.Film.1080p.x265-MeGusta",
                "best_rejected_bytes": 1 * G,
            },
            "at": 1700002000,
            "finished_at": 1700002050,
        })
        # 4. Failed Plex-only swap (can_add)
        store.save_replace_job("plex-only-1", {
            "state": "no_release",
            "background": True,
            "title": "Plex Only Film",
            "message": "Add this film to Radarr before replacing it.",
            "can_add": True,
            "at": 1700002500,
        })
        # 5. In-progress swap
        store.save_replace_job("season-9-1", {
            "state": "downloading",
            "background": True,
            "efficient": True,
            "title": "Active Show S1",
            "current_bytes": 12 * G,
            "release_bytes": 5 * G,
            "saved_bytes": 7 * G,
            "download_status": {"progress": 64},
            "episode_releases": [
                {"episode_id": 101, "title": "Active.Show.S01E01.1080p.x265-GRP", "guid": magnet},
            ],
            "at": 1700003000,
        })
        # 6. Deleted item
        store.add_reclaim_log({
            "id": "movie-gone",
            "title": "Removed Classic",
            "kind": "movie",
            "bytes": 5 * G,
            "action": "radarr",
            "path": "/media/movies/Removed Classic (1999)/Removed.Classic.mkv",
            "quality": "Bluray-1080p",
            "codec": "H.264",
            "services": {
                "radarr": {"status": "updated", "detail": "Deleted movie and files", "ts": 1700004000},
                "plex": {"status": "updated", "detail": "Library refreshed and trash emptied", "ts": 1700004005},
                "headroom": {"status": "updated", "detail": "Removed from library view", "ts": 1700004001},
            },
            "ts": 1700004000,
        })
        del_id = store.reclaim_log(limit=1)[0]["log_id"]

        # Legacy completed swap page
        r_leg = client.get("/headroom/activity/swap/movie-leg?_full=1")
        assert r_leg.status_code == 200
        h_leg = r_leg.data.decode("utf-8")
        assert "Not recorded" in h_leg
        assert "NTb" in h_leg
        assert "WEB-DL" in h_leg
        assert "71%" in h_leg
        assert "<details class=\"card settings-disclose act-disclose\">" in h_leg
        assert "<details class=\"card settings-disclose act-disclose\" open" not in h_leg

        # Secret redaction + XSS check on HTML & JSON
        r_sec_html = client.get("/headroom/activity/swap/movie-sec?_full=1")
        assert r_sec_html.status_code == 200
        h_sec = r_sec_html.data.decode("utf-8")
        assert "SUPERSECRET999" not in h_sec
        assert "tracker.example" not in h_sec
        assert "magnet:?" not in h_sec
        assert "<script>alert(1)</script>" not in h_sec
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in h_sec
        assert "btih:0123456789ab" in h_sec
        assert "Library refreshed and stale entries emptied" in h_sec

        r_sec_api = client.get("/headroom/api/activity/item/swap/movie-sec")
        assert r_sec_api.status_code == 200
        raw_api = r_sec_api.data.decode("utf-8")
        assert "SUPERSECRET999" not in raw_api
        assert "tracker.example" not in raw_api
        assert "magnet:?" not in raw_api
        data_sec = json.loads(raw_api)
        assert data_sec["outcome"] == "swapped"
        assert data_sec["services_updated_count"] == 3

        # Skipped quality guardrail page
        r_skip = client.get("/headroom/activity/swap/movie-skip?_full=1")
        assert r_skip.status_code == 200
        h_skip = r_skip.data.decode("utf-8")
        assert "Why it wasn’t swapped" in h_skip
        assert "Your original file is still in place and untouched." in h_skip
        assert "Try swap again" in h_skip
        assert "Quality.Film.1080p.x265-MeGusta" in h_skip.replace("<wbr>", "")

        # Can-add Plex-only page
        r_add = client.get("/headroom/activity/swap/plex-only-1?_full=1")
        assert r_add.status_code == 200
        assert "Add to Radarr" in r_add.data.decode("utf-8")

        # In-progress swap page (live polling flag + episode guid redaction)
        r_live = client.get("/headroom/activity/swap/season-9-1?_full=1")
        assert r_live.status_code == 200
        h_live = r_live.data.decode("utf-8")
        assert 'data-activity-detail-live="1"' in h_live
        assert "64%" in h_live
        assert "SUPERSECRET999" not in h_live
        assert "tracker.example" not in h_live

        # Delete detail page
        r_del = client.get(f"/headroom/activity/delete/{del_id}?_full=1")
        assert r_del.status_code == 200
        h_del = r_del.data.decode("utf-8")
        assert "Removed Classic" in h_del
        assert "Bluray-1080p" in h_del
        assert "Deleted movie and files" in h_del

        # Loading shell for detail page
        skel = client.get("/headroom/activity/swap/movie-leg", headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"})
        assert skel.status_code == 200
        assert b"data-skeleton" in skel.data

        # 404 checks
        assert client.get("/headroom/activity/swap/nonexistent?_full=1").status_code == 404
        assert client.get("/headroom/activity/delete/99999?_full=1").status_code == 404
        assert client.get("/headroom/activity/other/abc?_full=1").status_code == 404
        assert client.get("/headroom/api/activity/item/swap/nonexistent").status_code == 404
        assert client.get("/headroom/api/activity/item/other/abc").status_code == 404
    finally:
        store.close()


def test_activity_detail_requires_auth_when_enabled(tmp_path):
    app, _cfg, store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    try:
        store.save_replace_job("movie-1", {"state": "grabbed", "title": "Protected", "message": "Swapped"})
        r_html = client.get("/headroom/activity/swap/movie-1", follow_redirects=False)
        assert r_html.status_code == 302
        assert "/headroom/login" in r_html.headers.get("Location", "")
        r_api = client.get("/headroom/api/activity/item/swap/movie-1")
        assert r_api.status_code == 401
    finally:
        store.close()


def test_service_audit_trail_recording_in_replace_and_removal(tmp_path):
    from headroom import plex, replace
    _app, cfg, store, _mon = _make_app(tmp_path, live=True)
    try:
        # 1. _complete_swap records radarr/headroom updated and plex pending
        job = {"title": "Film", "current_bytes": 10 * G}
        replace._complete_swap(job, 4 * G, item_id="movie-42")
        assert job["finished_at"] > 0
        assert job["services"]["radarr"]["status"] == "updated"
        assert job["services"]["headroom"]["status"] == "updated"
        assert job["services"]["plex"]["status"] == "pending"
        store.save_replace_job("movie-42", job)

        # 2. _refresh_plex_after_swap updates persisted plex service status synchronously in test
        class SyncThread:
            def __init__(self, target, **kwargs):
                self._target = target
            def start(self):
                self._target()

        with patch.object(library, "source_of", return_value="live"), \
             patch.object(fixes, "plex_access", return_value=("http://plex.local", "tok")), \
             patch.object(plex, "safe_refresh_and_empty_trash", return_value=True), \
             patch.object(replace.threading, "Thread", SyncThread):
            replace._refresh_plex_after_swap(cfg, "movie-42", store=store)
        saved = store.replace_jobs()["movie-42"]
        assert saved["services"]["plex"]["status"] == "updated"

        # 3. _bg_one no_release persists search_summary and honest services
        store.save_replace_job("movie-43", {
            "background": True, "state": "queued", "title": "Skipped", "at": int(import_time := __import__("time").time()),
            "swap": False, "efficient": True,
        })
        fake_found = {
            "current_bytes": 8 * G,
            "runtime_min": 100,
            "releases": [{
                "title": "Skipped.1080p.x265-MeGusta",
                "bytes": 1 * G,
                "saved_bytes": 7 * G,
                "guid": "g-1",
                "indexer_id": 1,
                "custom_format_score": -100,
            }],
        }
        with patch.object(library, "source_of", return_value="live"), \
             patch.object(replace, "search", return_value=fake_found), \
             patch.object(replace, "_notify"):
            replace._bg_one(cfg, store, "movie-43")
        skipped = store.replace_jobs()["movie-43"]
        assert skipped["state"] == "no_release"
        assert skipped["search_summary"]["candidates_total"] == 1
        assert skipped["search_summary"]["smaller_count"] == 1
        assert skipped["services"]["radarr"]["status"] == "checked"
        assert skipped["services"]["plex"]["status"] == "unchanged"
        assert skipped["services"]["headroom"]["status"] == "updated"
        assert import_time > 0
    finally:
        store.close()


def _login_and_csrf(client):
    r = client.post(
        "/headroom/api/auth/login",
        json={"username": "admin", "password": "test-secret-pw"},
    )
    assert r.status_code == 200
    with client.session_transaction() as sess:
        csrf = sess.get("csrf") or "test-csrf-token"
        sess["csrf"] = csrf
    return {"X-CSRF-Token": csrf}


def test_attempted_and_ignored_swap_tabs_and_estimates(tmp_path, monkeypatch):
    import time
    from headroom.preview import model

    app, cfg, store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    try:
        headers = _login_and_csrf(client)
        now = int(time.time())
        view = {
            "now": now,
            "quota_raw": {"used": 0, "total": 100 * G, "free": 100 * G, "percent": 0.0, "change_24h": None, "change_7d": None, "ts": now},
            "percent_raw": 0.0,
            "entries": [
                {"id": "movie-fail", "kind": "movie", "title": "Director's <script>alert(1)</script> Cut", "bytes": 10 * G, "status": "ranked", "kept": False},
                {"id": "movie-skip", "kind": "movie", "title": "Skipped Film", "bytes": 10 * G, "status": "ranked", "kept": False},
                {"id": "movie-cancel", "kind": "movie", "title": "Cancelled Film", "bytes": 10 * G, "status": "ranked", "kept": False},
                {"id": "movie-changed", "kind": "movie", "title": "Changed Film", "bytes": 12 * G, "status": "ranked", "kept": False},
                {"id": "movie-active", "kind": "movie", "title": "Active Film", "bytes": 10 * G, "status": "ranked", "kept": False},
            ],
            "oversized": [
                {"id": "movie-fail", "kind": "movie", "title": "Director's <script>alert(1)</script> Cut", "bytes": 10 * G,
                 "typical_bytes": 4 * G, "savings_bytes": 6 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
                {"id": "movie-skip", "kind": "movie", "title": "Skipped Film", "bytes": 10 * G,
                 "typical_bytes": 4 * G, "savings_bytes": 4 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
                {"id": "movie-cancel", "kind": "movie", "title": "Cancelled Film", "bytes": 10 * G,
                 "typical_bytes": 4 * G, "savings_bytes": 3 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
                {"id": "movie-changed", "kind": "movie", "title": "Changed Film", "bytes": 12 * G,
                 "typical_bytes": 4 * G, "savings_bytes": 2 * G, "ratio": 3.0, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
                {"id": "movie-active", "kind": "movie", "title": "Active Film", "bytes": 10 * G,
                 "typical_bytes": 4 * G, "savings_bytes": 5 * G, "ratio": 2.5, "quality": "1080p", "resolution": "1080p", "codec": "H.264", "links_src": {}},
            ],
            "summary": {"suggested_bytes": 0, "suggested_count": 0, "never_bytes": 0, "never_count": 0,
                        "oversized_bytes": 20 * G, "oversized_count": 5, "categories": [], "junk_bytes": 0},
            "tree": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
            "chart": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
            "report": {"leftovers": {"enabled": False, "error": None, "items": [], "torrents": 0},
                       "junk": [], "files": [], "duplicates": []},
            "scan": {"ts": now, "total": 0},
            "look": {
                "h264": {
                    "count": 5, "bytes": 52 * G, "saving_bytes": 20 * G,
                    "items": [
                        {"id": "movie-fail", "kind": "movie", "title": "Director's <script>alert(1)</script> Cut", "bytes": 10 * G, "saving_bytes": 6 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                        {"id": "movie-skip", "kind": "movie", "title": "Skipped Film", "bytes": 10 * G, "saving_bytes": 4 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                        {"id": "movie-cancel", "kind": "movie", "title": "Cancelled Film", "bytes": 10 * G, "saving_bytes": 3 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                        {"id": "movie-changed", "kind": "movie", "title": "Changed Film", "bytes": 12 * G, "saving_bytes": 2 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
                        {"id": "movie-active", "kind": "movie", "title": "Active Film", "bytes": 10 * G, "saving_bytes": 5 * G, "quality": "1080p", "codec": "H.264", "links_src": {}},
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
        monkeypatch.setattr(library, "activate", lambda c, s=None: (model.set_live(True), model.use_runtime(None, now, view), "live")[2])
        monkeypatch.setattr(library, "maybe_ui_refresh", lambda c, s=None: None)
        monkeypatch.setattr(library, "start_warm", lambda *a, **k: None)

        store.save_replace_job("movie-fail", {"state": "failed", "current_bytes": 10 * G, "message": "Download stalled", "finished_at": now - 10})
        store.save_replace_job("movie-skip", {"state": "no_release", "current_bytes": 10 * G, "message": "Only low-bitrate releases available", "finished_at": now - 20})
        store.save_replace_job("movie-cancel", {"state": "cancelled", "current_bytes": 10 * G, "message": "Cancelled by user", "finished_at": now - 5})
        # File size on disk changed >2% since attempt (10 GB -> 12 GB), so it returns to To swap
        store.save_replace_job("movie-changed", {"state": "no_release", "current_bytes": 10 * G, "message": "No smaller release found", "finished_at": now - 30})

        for path in ("/headroom/reclaim/oversized?_full=1", "/headroom/reclaim/older?_full=1"):
            html = client.get(path).data.decode("utf-8")
            active_panel = html.split('data-swap-panel="active"')[1].split('data-swap-panel="attempted"')[0]
            attempted_panel = html.split('data-swap-panel="attempted"')[1].split('data-swap-panel="ignored"')[0]
            # 3 active: cancelled (3G) + changed (2G) + active (5G) = 10.0 GB
            assert "10.0" in html and "20.0" not in html
            assert "Active Film" in active_panel
            assert "Cancelled Film" in active_panel
            assert "Changed Film" in active_panel
            assert "movie-fail" not in active_panel
            assert "movie-skip" not in active_panel
            assert "movie-fail" in attempted_panel
            assert "movie-skip" in attempted_panel
            assert "<script>alert(1)</script>" not in html
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in attempted_panel
            assert "data-links-json='" in attempted_panel
            assert "Download stalled" in attempted_panel
            assert "Only low-bitrate releases available" in attempted_panel

        # Ignore/keep endpoint enforces CSRF and writes to unified Keeps
        no_csrf = client.post("/headroom/api/replace/ignore", json={"id": "movie-active", "ignore": True})
        assert no_csrf.status_code == 400

        r_ig = client.post(
            "/headroom/api/replace/ignore",
            json={"id": "movie-active", "ignore": True, "title": "Active Film", "bytes": 10 * G},
            headers=headers,
        )
        assert r_ig.status_code == 200
        assert "movie-active" in library.load_keeps(cfg, store)

        over_ig = client.get("/headroom/reclaim/oversized?_full=1").data.decode("utf-8")
        assert 'data-swap-panel="ignored"' not in over_ig
        active_panel = over_ig.split('data-swap-panel="active"')[1].split('data-swap-panel="attempted"')[0]
        assert "movie-active" not in active_panel
        # Remaining active estimate = cancelled (3G) + changed (2G) = 5.0 GB
        assert "5.0" in over_ig

        # Appears in unified /reclaim/kept
        kept_html = client.get("/headroom/reclaim/kept?_full=1").data.decode("utf-8")
        assert "Active Film" in kept_html
        assert 'data-id="movie-active"' in kept_html

        # Unkeep restores title to To swap
        r_un = client.post("/headroom/api/unkeep", json={"id": "movie-active"}, headers=headers)
        assert r_un.status_code == 200
        assert "movie-active" not in library.load_keeps(cfg, store)
        over_restored = client.get("/headroom/reclaim/oversized?_full=1").data.decode("utf-8")
        assert "movie-active" in over_restored.split('data-swap-panel="active"')[1].split('data-swap-panel="attempted"')[0]
    finally:
        store.close()


def test_manual_swap_search_and_grab_metadata(tmp_path, monkeypatch):
    import time
    from headroom import replace
    from headroom.preview import model

    app, cfg, store, _mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    try:
        headers = _login_and_csrf(client)
        now = int(time.time())
        view = {
            "now": now,
            "entries": [
                {"id": "movie-1", "kind": "movie", "title": "Manual Movie", "bytes": 10 * G, "quality": "1080p", "_runtime_min": 100, "status": "ranked", "kept": False},
                {"id": "season-10-1", "kind": "season", "title": "Manual Show S1", "bytes": 20 * G, "quality": "1080p", "_runtime_min": 400, "status": "ranked", "kept": False},
            ],
            "oversized": [],
            "summary": {},
            "tree": {"name": "Used", "bytes": 0, "total": 0, "free": 0, "children": []},
            "look": model.build_look([]),
            "watch_version": model.WATCH_VERSION,
        }
        monkeypatch.setattr(library, "activate", lambda c, s=None: (model.set_live(True), model.use_runtime(None, now, view), "live")[2])
        monkeypatch.setattr(library, "maybe_ui_refresh", lambda c, s=None: None)
        monkeypatch.setattr(library, "source_of", lambda c: "live")

        class FakeRadarr:
            def __init__(self, *a, **k):
                pass
            def movie(self, mid):
                return {"id": mid, "originalLanguage": {"name": "English"}, "movieFile": {}}
            def quality_profiles(self):
                return []
            def releases(self, mid):
                return [
                    # Smaller H.264 release (non-HEVC warning)
                    {"guid": "g-h264", "indexerId": 1, "indexer": "Idx1", "title": "Manual.Movie.2024.1080p.WEB-DL.x264-GRP",
                     "size": 4 * G, "seeders": 12, "videoCodec": "x264", "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}, "customFormatScore": 10},
                    # Smaller 720p HEVC (different resolution warning)
                    {"guid": "g-720p", "indexerId": 1, "indexer": "Idx1", "title": "Manual.Movie.2024.720p.WEB-DL.x265-NTb",
                     "size": 3 * G, "seeders": 8, "videoCodec": "x265", "quality": {"quality": {"name": "WEBDL-720p", "resolution": 720}}, "customFormatScore": 5},
                    # Junk release — must remain excluded even in manual=1
                    {"guid": "g-cam", "indexerId": 1, "indexer": "Idx1", "title": "Manual.Movie.2024.1080p.HDCAM.x265-BAD",
                     "size": 2 * G, "seeders": 50, "videoCodec": "x265", "quality": {"quality": {"name": "HDTV-1080p", "resolution": 1080}}, "customFormatScore": 0},
                    # Blocking rejection — must remain excluded even in manual=1
                    {"guid": "g-block", "indexerId": 1, "indexer": "Idx1", "title": "Manual.Movie.2024.1080p.WEB-DL.x265-BLK",
                     "size": 3 * G, "seeders": 10, "videoCodec": "x265", "rejected": True, "rejections": ["Unknown series"],
                     "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}, "customFormatScore": 0},
                ]

        class FakeSonarr:
            def __init__(self, *a, **k):
                pass
            def series_one(self, sid):
                return {"id": sid, "originalLanguage": {"name": "English"}}
            def quality_profiles(self):
                return []
            def releases(self, series_id, season_number):
                return [
                    # Single-episode release — must NOT appear in season manual extras
                    {"guid": "g-ep1", "indexerId": 2, "indexer": "IdxTV", "title": "Manual.Show.S01E01.1080p.WEB-DL.x264-GRP",
                     "size": 1 * G, "seeders": 20, "fullSeason": False, "videoCodec": "x264",
                     "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}},
                    # Full season pack non-HEVC — allowed in manual=1 with warning + full_season=True
                    {"guid": "g-pack", "indexerId": 2, "indexer": "IdxTV", "title": "Manual.Show.S01.1080p.WEB-DL.x264-GRP",
                     "size": 8 * G, "seeders": 14, "fullSeason": True, "videoCodec": "x264",
                     "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}},
                ]

        monkeypatch.setattr(replace, "Radarr", FakeRadarr)
        monkeypatch.setattr(replace, "Sonarr", FakeSonarr)
        monkeypatch.setattr(replace, "_episode_bundle", lambda *a, **k: [])

        rm = client.get("/headroom/api/replace/search?id=movie-1&efficient=1&swap=0&manual=1")
        assert rm.status_code == 200
        m_rels = rm.get_json()["releases"]
        m_guids = {r["guid"] for r in m_rels}
        assert "g-h264" in m_guids
        assert "g-720p" in m_guids
        assert "g-cam" not in m_guids
        assert "g-block" not in m_guids
        for r in m_rels:
            assert r.get("warning")

        rs = client.get("/headroom/api/replace/search?id=season-10-1&efficient=1&swap=0&manual=1")
        assert rs.status_code == 200
        s_rels = rs.get_json()["releases"]
        s_guids = {r["guid"] for r in s_rels}
        assert "g-ep1" not in s_guids
        assert "g-pack" in s_guids
        pack = next(r for r in s_rels if r["guid"] == "g-pack")
        assert pack.get("full_season") is True
        assert pack.get("warning")

        # Grab with manual release metadata (fixture mode)
        monkeypatch.setattr(library, "source_of", lambda c: "fixture")
        store.save_replace_job("movie-1", {"state": "no_release", "dismissed": True, "message": "Old skip"})
        rg = client.post(
            "/headroom/api/replace/grab",
            json={
                "id": "movie-1",
                "guid": "g-h264",
                "indexer_id": 1,
                "release": {
                    "title": "Manual.Movie.2024.1080p.WEB-DL.x264-GRP",
                    "bytes": 4 * G,
                    "saved_bytes": 6 * G,
                    "quality": "WEBDL-1080p",
                    "codec": "H.264",
                    "resolution": "1080p",
                    "indexer": "Idx1",
                    "seeders": 12,
                    "custom_format_score": 10,
                    "swap_mode": "older",
                },
            },
            headers=headers,
        )
        assert rg.status_code == 200
        saved = store.replace_jobs()["movie-1"]
        assert saved["manual"] is True
        assert saved["background"] is True
        assert saved["dismissed"] is False
        assert saved["efficient"] is True
        assert saved["swap"] is False
        assert saved["swap_mode"] == "older"
        assert saved["release_title"] == "Manual.Movie.2024.1080p.WEB-DL.x264-GRP"
        assert saved["release_bytes"] == 4 * G
        assert saved["saved_bytes"] == 6 * G
        assert saved["release_indexer"] == "Idx1"
        assert saved["release_seeders"] == 12
        assert saved["release_cf_score"] == 10
    finally:
        store.close()


def test_activity_cancel_swaps_fixes_scan_and_guards(tmp_path, monkeypatch):
    import time
    from headroom import replace, stalls

    app, cfg, store, mon = _make_app(tmp_path, auth=True)
    client = app.test_client()
    try:
        # Unauthenticated request rejected
        assert client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-1"}).status_code == 401
        headers = _login_and_csrf(client)
        # Missing CSRF rejected
        assert client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-1"}).status_code == 400
        # Sync is not cancellable
        assert client.post("/headroom/api/activity/cancel", json={"kind": "sync", "id": "sync"}, headers=headers).status_code == 400

        with patch.object(library, "sync_status", return_value={"live": True, "running": True}):
            snap = activity.snapshot(cfg, store, mon, mode="live", state="ready")
            sync_row = next(it for it in snap["in_progress"] if it["kind"] == "sync")
            assert sync_row["cancellable"] is False

        now = int(time.time())
        # 1. Queued swap cancel removes from _BG_QUEUE, persists cancelled, and advance_swap preserves it
        store.save_replace_job("movie-q", {"state": "queued", "background": True, "efficient": True, "title": "Queued Film", "at": now})
        with replace._BG_LOCK:
            replace._BG_QUEUE[:] = ["movie-q"]
            replace._CANCELLED.clear()
        rq = client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-q"}, headers=headers)
        assert rq.status_code == 200
        with replace._BG_LOCK:
            assert "movie-q" not in replace._BG_QUEUE
            assert "movie-q" in replace._CANCELLED
        assert store.replace_jobs()["movie-q"]["state"] == "cancelled"
        assert replace.advance_swap(cfg, store, "movie-q") is True
        assert store.replace_jobs()["movie-q"]["state"] == "cancelled"

        snap_after = activity.snapshot(cfg, store, mon, mode="live", state="ready")
        assert snap_after["summary"]["cancelled_swap_count"] == 1
        assert snap_after["summary"]["not_swapped_count"] == 1
        det_html = client.get("/headroom/activity/swap/movie-q?_full=1").data.decode("utf-8")
        assert "Cancelled" in det_html
        assert "Swap was cancelled" in det_html

        # 2. Searching swap cancelled before grab() aborts cleanly in _bg_one
        store.save_replace_job("movie-srch", {"state": "searching", "background": True, "efficient": True, "title": "Search Film", "at": now})
        grab_called = []

        def fake_search_and_cancel(*a, **k):
            with replace._BG_LOCK:
                replace._CANCELLED.add("movie-srch")
            return {"current_bytes": 10 * G, "runtime_min": 100, "releases": [{"guid": "g1", "indexer_id": 1, "bytes": 3 * G, "saved_bytes": 7 * G, "title": "Search.Film.1080p.x265-NTb"}]}

        with patch.object(library, "source_of", return_value="live"), \
             patch.object(replace, "search", side_effect=fake_search_and_cancel), \
             patch.object(replace, "grab", side_effect=lambda *a, **k: grab_called.append(1)):
            replace._bg_one(cfg, store, "movie-srch")
        assert grab_called == []

        # 3. Downloading swap in live mode deletes deduplicated queue item and records services
        store.save_replace_job("movie-55", {"state": "downloading", "background": True, "title": "DL Film", "download_id": "DL123", "at": now})
        deleted_calls = []

        class FakeClient:
            def delete(self, path, params=None):
                deleted_calls.append((path, params))

        class FakeRadarr:
            def __init__(self, *a, **k):
                pass
            def movie(self, mid):
                return {"id": mid, "path": "/media/movies/DL Film"}

        dup_rows = [
            {"id": 55, "downloadId": "DL123", "trackedDownloadState": "downloading", "outputPath": "/downloads/DL.Film"},
            {"id": 56, "downloadId": "dl123", "trackedDownloadState": "downloading", "outputPath": "/downloads/DL.Film"},
        ]
        with patch.object(library, "source_of", return_value="live"), \
             patch.object(replace, "_queue_rows", return_value=dup_rows), \
             patch.object(replace, "Radarr", FakeRadarr), \
             patch.object(stalls, "client_for", return_value=FakeClient()):
            rdl = client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-55"}, headers=headers)
        assert rdl.status_code == 200
        assert len(deleted_calls) == 1
        assert deleted_calls[0] == ("/api/v3/queue/55", {"removeFromClient": "true", "blocklist": "false", "skipRedownload": "true"})
        dl_job = store.replace_jobs()["movie-55"]
        assert dl_job["state"] == "cancelled"
        assert dl_job["services"]["radarr"]["status"] == "updated"

        # 4. Guards: import_pending, trackedDownloadState=importing, and output inside library folder all refuse 409
        store.save_replace_job("movie-59", {"state": "downloading", "import_pending": True, "title": "Imp Film", "at": now})
        assert client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-59"}, headers=headers).status_code == 409

        store.save_replace_job("movie-60", {"state": "downloading", "download_id": "IMP2", "title": "Imp2", "at": now})
        with patch.object(library, "source_of", return_value="live"), \
             patch.object(replace, "_queue_rows", return_value=[{"id": 60, "downloadId": "IMP2", "trackedDownloadState": "importing"}]), \
             patch.object(replace, "Radarr", FakeRadarr):
            assert client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-60"}, headers=headers).status_code == 409

        store.save_replace_job("movie-61", {"state": "downloading", "download_id": "INLIB", "title": "InLib", "at": now})
        with patch.object(library, "source_of", return_value="live"), \
             patch.object(replace, "_queue_rows", return_value=[{"id": 61, "downloadId": "INLIB", "trackedDownloadState": "downloading", "outputPath": "/media/movies/DL Film/sub"}]), \
             patch.object(replace, "Radarr", FakeRadarr):
            assert client.post("/headroom/api/activity/cancel", json={"kind": "swap", "id": "movie-61"}, headers=headers).status_code == 409

        # 5. Fixes job cancellation stops before remaining items and updates snapshot cancellable=False while stopping
        with fixes._JOB_LOCK:
            fixes._JOB_CANCEL.clear()
            fixes._JOB.clear()
            fixes._JOB.update({"running": True, "cancelling": False, "cancelled": False, "total": 3, "done": 0, "current": "A", "results": []})
        rf = client.post("/headroom/api/activity/cancel", json={"kind": "fix", "id": "fixes-job"}, headers=headers)
        assert rf.status_code == 200
        assert fixes._JOB_CANCEL.is_set() is True
        snap_fix = activity.snapshot(cfg, store, mon, mode="live", state="ready")
        fix_row = next(it for it in snap_fix["in_progress"] if it["kind"] == "fix")
        assert fix_row["cancellable"] is False
        assert fix_row["state"] == "Stopping"
        processed = []
        with patch.object(fixes, "apply_fix", side_effect=lambda *a, **k: processed.append(1)):
            fixes._run_job(cfg, store, [{"id": "1"}, {"id": "2"}], fixture=False)
        assert processed == []
        assert fixes.job_status()["cancelled"] is True
        assert fixes.job_status()["running"] is False

        # 6. Monitor scan cancellation terminates proc without setting scan_error
        class FakeProc:
            def __init__(self):
                self.terminated = False
            def poll(self):
                return None
            def terminate(self):
                self.terminated = True

        proc = FakeProc()
        mon.scanning = True
        mon._scan_proc = proc
        mon.scan_error = None
        rs = client.post("/headroom/api/activity/cancel", json={"kind": "scan", "id": "scan"}, headers=headers)
        assert rs.status_code == 200
        assert proc.terminated is True
        assert mon._scan_cancelled is True
        assert mon.scan_error is None
        with replace._BG_LOCK:
            replace._CANCELLED.clear()
            replace._BG_QUEUE.clear()
        mon.scanning = False
        mon._scan_proc = None
        mon._scan_cancelled = False
    finally:
        store.close()



