"""Tests for chart Day view / estimate removal and fast/spinner deletion UX."""

from __future__ import annotations

import textwrap
from pathlib import Path

from werkzeug.security import generate_password_hash

from headroom import library, removal, snapshots
from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.preview import model
from headroom.storage import Store


ROOT = Path(__file__).resolve().parent.parent


def _fixture_app(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = fixture
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    return create_app(cfg, store, Monitor(cfg, store))


def test_overview_has_day_range_defaults_to_week_and_hides_estimates(tmp_path):
    app = _fixture_app(tmp_path)
    client = app.test_client()
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    for rng in ("24h", "7d", "30d", "90d", "1y"):
        assert f'value="{rng}"' in html
    assert 'value="7d" checked' in html
    assert "data-estimate-key" not in html
    assert "Estimated data is shown" not in html

    day = client.get("/api/library/history?range=24h").get_json()
    assert day["range"] == "24h"
    assert day["grain"] == "hourly"
    assert day["points"]
    assert day["estimated"] == [False] * len(day["points"])
    assert day["estimate_note"] is None


def test_look_template_and_js_have_spinners_and_sheet_errors(tmp_path):
    app = _fixture_app(tmp_path)
    client = app.test_client()
    dup_html = client.get("/reclaim/duplicates").get_data(as_text=True)
    inc_html = client.get("/reclaim/incomplete").get_data(as_text=True)
    assert "data-duplicate-error" in dup_html
    assert "data-partial-error" in inc_html

    js = (ROOT / "headroom/static/preview/preview.js").read_text()
    assert "function setButtonBusy(" in js
    assert 'setButtonBusy(button, true, "Preparing…")' in js
    assert 'setButtonBusy(confirmBtn, true, "Deleting…")' in js
    assert "is-estimate" not in js
    assert "data-estimate-key" not in js


def test_capture_prefers_quota_json_when_view_missing(tmp_path, monkeypatch):
    from test_backend import FAKE_QUOTA, RADARR_KEY, SONARR_KEY, TAUTULLI_KEY

    script = tmp_path / "fakequota"
    script.write_text(FAKE_QUOTA)
    script.chmod(0o755)
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        [monitor]
        quota_command = {script}
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = live
        [tautulli]
        url = https://box.example/tautulli
        api_key = {TAUTULLI_KEY}
        [sonarr]
        url = https://box.example/sonarr
        api_key = {SONARR_KEY}
        [radarr]
        url = https://box.example/radarr
        api_key = {RADARR_KEY}
        [auth]
        username = me
        password_hash = {generate_password_hash("pw")}
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    gib = 1024 ** 3
    store.add_reading(900 * gib, 1000 * gib, ts=1700000000)
    store.save_library_state(
        payloads={
            "quota.json": {
                "movies_bytes": 400 * gib,
                "tv_bytes": 300 * gib,
                "music_bytes": 50 * gib,
                "downloads_bytes": 20 * gib,
                "junk_bytes": 10 * gib,
            }
        }
    )
    monkeypatch.setattr("time.time", lambda: 1700000000)
    row = snapshots.capture(cfg, store, 1700000000, movies=[{"sizeOnDisk": 1 * gib}], series=[])
    assert row["movies"] == 400 * gib
    assert row["tv"] == 300 * gib
    assert row["other"] == 120 * gib


def test_removal_uses_view_space_roots_skips_duplicate_log_and_prunes(tmp_path, monkeypatch):
    from test_backend import RADARR_KEY, SONARR_KEY, TAUTULLI_KEY

    movies_dir = tmp_path / "Movies"
    movies_dir.mkdir()
    dup_file = movies_dir / "Example.2020.mkv"
    dup_file.write_bytes(b"x" * 1024)

    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = live
        [tautulli]
        url = https://box.example/tautulli
        api_key = {TAUTULLI_KEY}
        [sonarr]
        url = https://box.example/sonarr
        api_key = {SONARR_KEY}
        [radarr]
        url = https://box.example/radarr
        api_key = {RADARR_KEY}
        [auth]
        username = me
        password_hash = {generate_password_hash("pw")}
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    view = {
        "entries": [],
        "space_roots": {"movies": [str(movies_dir)], "tv": []},
        "look": {
            "duplicates": {
                "count": 1,
                "bytes": 1024,
                "items": [{
                    "id": "copy-test123",
                    "title": "Example · second copy",
                    "path": str(dup_file),
                    "files": [str(dup_file)],
                    "bytes": 1024,
                    "media": "movie",
                    "section_id": "",
                }],
            },
            "incomplete": {"count": 0, "bytes": 0, "items": []},
        },
    }
    library.publish_view(store, view)
    model.set_live(True)
    model.use_runtime(None, 1700000000, view)
    monkeypatch.setattr(removal, "_sync_after_delete", lambda *a, **kw: None)

    def _forbid_state():
        raise AssertionError("removal should not call store.library_state() when view has space_roots")

    monkeypatch.setattr(store, "library_state", _forbid_state)

    # First delete removes file and logs 1 reclaim entry.
    res1 = removal.execute(cfg, [{"id": "copy-test123"}], store)
    assert res1["ok"] is True
    assert res1["bytes"] == 1024
    assert not dup_file.exists()
    assert len(store.reclaim_log()) == 1
    assert library.published_view(store)["look"]["duplicates"]["items"] == []

    # Second delete against already-missing file succeeds without duplicate log or freed bytes.
    model.use_runtime(None, 1700000000, view)
    res2 = removal.execute(cfg, [{"id": "copy-test123"}], store)
    assert res2["ok"] is True
    assert res2["bytes"] == 0
    assert len(store.reclaim_log()) == 1
