import sqlite3
import threading
import time
import textwrap
from datetime import datetime, timezone

import pytest
from werkzeug.security import generate_password_hash

from headroom import library, snapshots
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store
from test_backend import (
    FAKE_QUOTA, RADARR_KEY, SONARR_KEY, TAUTULLI_KEY, FakeServices,
)

# 15 Jan 2026 12:00 UTC, frozen for capture, rollup and chart windows.
NOW = int(datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc).timestamp())
HOUR = 3600
DAY = 86400
GiB = 1024 ** 3


@pytest.fixture
def live_env(tmp_path, monkeypatch):
    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(0o755)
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
        [library]
        source = live
        [tautulli]
        url = https://box.example/tautulli
        api_key = %s
        [sonarr]
        url = https://box.example/sonarr
        api_key = %s
        [radarr]
        url = https://box.example/radarr
        api_key = %s
        [auth]
        username = me
        password_hash = %s
    """ % (script, tmp_path, tmp_path / "data", TAUTULLI_KEY, SONARR_KEY, RADARR_KEY,
           generate_password_hash("pw"))))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    store.add_reading(850 * GiB, 1000 * GiB, ts=NOW - 40 * DAY)
    store.add_reading(850 * GiB, 1000 * GiB, ts=NOW)
    fake = FakeServices()
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    monkeypatch.setattr("time.time", lambda: NOW)
    library.invalidate()
    model.clear_runtime()
    return cfg, store, Monitor(cfg, store), fake


def _client(cfg, store, mon):
    client = create_app(cfg, store, mon).test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Basic bWU6cHc="
    return client


def test_capture_records_split_and_skips_the_same_hour(live_env):
    cfg, store, _mon, fake = live_env
    row = snapshots.capture(cfg, store, NOW)
    assert row["movies"] == 8 * GiB
    assert row["tv"] == 8 * GiB
    assert row["used"] == 850 * GiB
    assert row["total"] == 1000 * GiB
    assert row["other"] == 850 * GiB - 16 * GiB
    assert row["other"] >= 0
    again = snapshots.capture(cfg, store, NOW + 600)
    assert again["ts"] == NOW
    assert len(store.library_hourly_since(0)) == 1
    later = snapshots.capture(cfg, store, NOW + HOUR)
    assert later["ts"] == NOW + HOUR
    assert len(store.library_hourly_since(0)) == 2
    assert any("/api/v3/movie" in call["url"] for call in fake.calls)
    assert any("/api/v3/series" in call["url"] for call in fake.calls)
    assert not any("/api/v3/episodefile" in call["url"] for call in fake.calls)
    assert not any("/api/v3/moviefile" in call["url"] for call in fake.calls)
    assert RADARR_KEY not in str(store.latest_library_hourly())


def test_other_is_clamped_at_zero(live_env):
    cfg, store, _mon, _fake = live_env
    store.add_reading(4 * GiB, 1000 * GiB, ts=NOW + 10)
    row = snapshots.capture(cfg, store, NOW)
    assert row["movies"] + row["tv"] > row["used"]
    assert row["other"] == 0


def test_rollup_keeps_the_last_hourly_value_and_drops_hourly_rows(live_env):
    cfg, store, _mon, _fake = live_env
    old_day = snapshots.day_start(NOW - 40 * DAY)
    store.add_library_hourly(old_day + 2 * HOUR, 100, 200, 10, 20, 70)
    store.add_library_hourly(old_day + 20 * HOUR, 150, 200, 30, 40, 80)
    recent = NOW - 2 * DAY
    store.add_library_hourly(recent, 160, 200, 31, 41, 88)
    rolled = snapshots.rollup(store, NOW)
    assert rolled == 1
    daily = store.library_daily_since(0)
    assert len(daily) == 1
    assert daily[0]["ts"] == old_day + 20 * HOUR
    assert daily[0]["used"] == 150
    assert daily[0]["movies"] == 30
    assert daily[0]["tv"] == 40
    assert daily[0]["other"] == 80
    hourly = store.library_hourly_since(0)
    assert [row["ts"] for row in hourly] == [recent]
    snapshots.rollup(store, NOW + 400 * DAY)
    assert store.library_daily_since(0)
    assert any(row["day"] == old_day for row in store.library_daily_since(0))


def test_chart_uses_hourly_then_daily_without_estimates(live_env):
    cfg, store, mon, _fake = live_env
    snapshots.capture(cfg, store, NOW - 2 * HOUR)
    snapshots.capture(cfg, store, NOW)
    day = snapshots.chart_payload(cfg, store, "24h", NOW)
    assert day["range"] == "24h"
    assert day["grain"] == "hourly"
    assert len(day["points"]) == 2
    assert day["estimated"] == [False, False]
    assert day["estimate_note"] is None

    week = snapshots.chart_payload(cfg, store, "7d", NOW)
    assert week["grain"] == "hourly"
    assert len(week["points"]) == 2
    assert week["estimated"] == [False, False]
    assert week["estimate_note"] is None
    assert week["points"][-1][1] == 8 * GiB
    assert week["points"][-1][2] == 8 * GiB

    # With < 2 UTC days recorded, daily ranges fall back to real hourly points.
    year = snapshots.chart_payload(cfg, store, "1y", NOW)
    assert year["grain"] == "daily"
    assert len(year["points"]) == 2
    assert year["estimated"] == [False, False]
    assert year["estimate_note"] is None

    client = _client(cfg, store, mon)
    body = client.get("/headroom/api/library/history?range=7d").get_json()
    assert body["grain"] == "hourly"
    assert body["points"]
    assert not any(body["estimated"])
    assert body["estimate_note"] is None
    assert RADARR_KEY not in str(body)
    day_body = client.get("/headroom/api/library/history?range=24h").get_json()
    assert day_body["grain"] == "hourly"
    assert len(day_body["points"]) == 2
    month = client.get("/headroom/api/library/history?range=90d").get_json()
    assert month["grain"] == "daily"


def test_chart_does_not_write_snapshots(live_env):
    cfg, store, _mon, _fake = live_env
    snapshots.capture(cfg, store, NOW)
    before = store.library_hourly_since(0)
    payload = snapshots.chart_payload(cfg, store, "30d", NOW)
    assert payload["estimated"] == [False] * len(payload["points"])
    assert payload["estimate_note"] is None
    assert store.library_hourly_since(0) == before
    assert store.library_daily_since(0) == []
    con = sqlite3.connect(str(store.path))
    hourly = con.execute("SELECT COUNT(*) FROM library_hourly").fetchone()[0]
    daily = con.execute("SELECT COUNT(*) FROM library_daily").fetchone()[0]
    con.close()
    assert hourly == 1
    assert daily == 0


def test_capture_prefers_view_categories_over_radarr_only_lists(live_env):
    cfg, store, _mon, _fake = live_env
    # Simulate a live instance where Plex has untracked movies/TV on disk beyond Radarr/Sonarr.
    store.save_library_state(
        view={
            "summary": {
                "categories": [
                    {"key": "movies", "bytes": 500 * GiB},
                    {"key": "tv", "bytes": 250 * GiB},
                    {"key": "music", "bytes": 50 * GiB},
                    {"key": "downloads", "bytes": 10 * GiB},
                    {"key": "junk", "bytes": 5 * GiB},
                    {"key": "other", "bytes": 35 * GiB},
                ]
            }
        }
    )
    radarr_only = [{"id": 1, "sizeOnDisk": 8 * GiB}]
    sonarr_only = [{"id": 1, "statistics": {"sizeOnDisk": 8 * GiB}}]
    row = snapshots.capture(cfg, store, NOW, movies=radarr_only, series=sonarr_only)
    assert row["movies"] == 500 * GiB
    assert row["tv"] == 250 * GiB
    assert row["music"] == 50 * GiB
    assert row["downloads"] == 10 * GiB
    assert row["junk"] == 5 * GiB
    assert row["other"] == 35 * GiB


def test_history_request_reads_stored_rows_only(live_env):
    cfg, store, mon, fake = live_env
    assert store.latest_library_hourly() is None
    client = _client(cfg, store, mon)
    before = len(fake.calls)
    body = client.get("/headroom/api/library/history?range=7d").get_json()
    assert store.latest_library_hourly() is None
    assert body["points"] == []
    assert body["estimated"] == []
    assert body["estimate_note"] is None
    assert len(fake.calls) == before
    snapshots.capture(cfg, store, NOW)
    body = client.get("/headroom/api/library/history?range=7d").get_json()
    assert len(body["points"]) == 1
    assert body["estimated"] == [False]
    assert body["estimate_note"] is None


def test_fixture_history_stays_on_sample_data(tmp_path, monkeypatch):
    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(0o755)
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent("""
        [server]
        port = 12345
        [monitor]
        quota_command = %s
        [directories]
        path = %s
        [storage]
        data_dir = %s
        [library]
        source = fixture
    """ % (script, tmp_path, tmp_path / "data")))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    client = create_app(cfg, store, Monitor(cfg, store)).test_client()
    body = client.get("/api/library/history?range=90d").get_json()
    assert body["points"]
    assert body["estimated"] == [False] * len(body["points"])
    assert store.latest_library_hourly() is None


def test_history_migration_rewrites_old_splits_once(live_env):
    from headroom import categories

    cfg, store, mon, fake = live_env
    library.sync(cfg, store, full=True)
    # The sync starts a warm-up that can also migrate history. Wait for it
    # before resetting the schema version for this test.
    deadline = time.monotonic() + 30
    for thread in threading.enumerate():
        if thread.name == "library-warm":
            thread.join(max(0, deadline - time.monotonic()))
            assert not thread.is_alive(), "Library warm-up did not finish"
    quota = (store.library_state() or {}).get("payloads", {}).get("quota.json") or {}
    store.set_schema_version(0)
    store.add_library_hourly(NOW - 2 * HOUR, 850 * GiB, 1000 * GiB, 8 * GiB, 8 * GiB, 834 * GiB)
    store.add_library_hourly(NOW, 850 * GiB, 1000 * GiB, 8 * GiB, 8 * GiB, 834 * GiB)
    before = len(fake.calls)
    assert snapshots.migrate_history(store) is True
    assert store.schema_version() == 2
    assert snapshots.migrate_history(store) is False
    assert len(fake.calls) == before
    latest = store.latest_library_hourly()
    library.activate(cfg, store)
    state = store.library_state()
    model.use_runtime(state["payloads"], NOW, state.get("view"))
    summary = model.build_summary()
    cats = {row["key"]: row["bytes"] for row in summary["categories"]}
    assert latest["movies"] == cats["movies"]
    assert latest["tv"] == cats["tv"]
    assert latest["music"] == cats.get("music", 0)
    assert latest["other"] == cats["other"]
    assert latest["downloads"] == cats.get("downloads", 0)
    assert latest["junk"] == cats["junk"]
    older = store.library_hourly_since(0)[0]
    assert older["other"] < older["used"]
    assert (older["movies"] + older["tv"] + older["music"] + older["other"]
            + older["downloads"] + older["junk"]) <= older["used"]

    client = _client(cfg, store, mon)
    payload = client.get("/headroom/api/library/history?range=7d").get_json()
    recorded = [point for point, flag in zip(payload["points"], payload["estimated"]) if not flag]
    assert recorded
    point = recorded[-1]
    assert point[1] == cats["movies"]
    assert point[2] == cats["tv"]
    assert point[3] == cats.get("music", 0)
    assert point[4] == cats["other"]
    assert point[5] == cats.get("downloads", 0)
    assert point[6] == cats["junk"]
