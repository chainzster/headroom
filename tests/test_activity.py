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

