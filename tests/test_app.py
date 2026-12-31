import os
import stat
import textwrap
import time

import pytest
from werkzeug.security import generate_password_hash

from headroom.app import create_app
from headroom.config import ConfigError, load_config
from headroom.monitor import Monitor
from headroom.storage import Store

FAKE_QUOTA = """#!/bin/sh
cat <<'OUT'
Disk quotas for user test (uid 1000):
     Filesystem   space   quota   limit   grace   files   quota   limit   grace
      /dev/sda1    850G   1000G   1000G            10       0       0
OUT
"""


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


def test_config_and_status(env):
    cfg, store, mon, _ = env
    assert cfg.base_url == "/headroom"
    mon.poll_once()
    assert mon.last_error is None
    client = create_app(cfg, store, mon).test_client()

    r = client.get("/headroom/api/status").get_json()
    assert r["level"] == "warning"
    assert r["reading"]["percent"] == 85.0

    # /headroom -> /headroom/ so relative asset and API URLs resolve correctly
    redir = client.get("/headroom")
    assert redir.status_code in (301, 308)
    assert redir.headers["Location"].endswith("/headroom/")
    assert b"Headroom" in client.get("/headroom/").data
    assert client.get("/headroom/static/app.js").status_code == 200
    assert len(client.get("/headroom/api/history?range=24h").get_json()["points"]) == 1


def test_history_downsampling_and_prune(env):
    cfg, store, mon, _ = env
    now = int(time.time())
    for i in range(2000):
        store.add_reading(i, 10000, ts=now - 86400 * 2 + i * 60)
    store.add_reading(1, 10000, ts=now - 86400 * 400)
    assert len(store.history(now - 86400 * 7)) <= 401
    assert store.prune(365) == 1


def test_directory_scan(env):
    cfg, store, mon, _ = env
    os.makedirs(os.path.join(cfg.scan_path, "big", "inner"))
    with open(os.path.join(cfg.scan_path, "big", "inner", "f"), "wb") as fh:
        fh.write(b"x" * 500000)
    mon.scan_once()
    assert mon.scan_error is None
    top = store.dir_listing("", 5)
    assert top["directories"][0]["name"] == "big"
    assert top["directories"][0]["expandable"] is True
    inner = store.dir_listing("big", 5)["directories"][0]
    assert inner["path"] == "big/inner"


def test_directory_drill_down_api(env):
    cfg, store, mon, _ = env
    cfg.top_n = 2
    store.save_scan(cfg.scan_path, 1000, [
        ("files", 900), ("files/a", 500), ("files/b", 300), ("files/c", 50),
        ("files/a/deep", 400), ("misc", 60),
    ], 1.0)
    client = create_app(cfg, store, mon).test_client()

    top = client.get("/headroom/api/directories").get_json()["scan"]["listing"]
    assert [d["name"] for d in top["directories"]] == ["files", "misc"]
    assert top["loose"] == 40 and top["rest"] == {"count": 0, "bytes": 0}

    files = client.get("/headroom/api/directories?path=files").get_json()["scan"]["listing"]
    assert files["bytes"] == 900
    assert [d["path"] for d in files["directories"]] == ["files/a", "files/b"]
    assert files["directories"][0]["expandable"] is True
    assert files["directories"][1]["expandable"] is False
    assert files["rest"] == {"count": 1, "bytes": 50}
    assert files["loose"] == 50

    # Unknown path falls back to the top level instead of an empty list.
    gone = client.get("/headroom/api/directories?path=nope").get_json()["scan"]["listing"]
    assert gone["path"] == ""


def test_legacy_scan_table_is_migrated(tmp_path):
    import sqlite3
    db = tmp_path / "h.db"
    con = sqlite3.connect(str(db))
    con.executescript(
        "CREATE TABLE dir_scan (id INTEGER PRIMARY KEY, ts INTEGER, root TEXT, "
        "total INTEGER, duration REAL);"
        "INSERT INTO dir_scan VALUES (1, 1, '/h', 5, 0.1);"
        "CREATE TABLE dir_sizes (name TEXT, bytes INTEGER);")
    con.commit(); con.close()
    store = Store(db)
    assert store.scan_info() is None  # forces a new multi-level scan soon


def test_auth(env):
    cfg, store, mon, _ = env
    cfg.username, cfg.password_hash = "me", generate_password_hash("pw")
    client = create_app(cfg, store, mon).test_client()
    assert client.get("/api/status").status_code == 401
    assert client.get("/healthz").status_code == 200
    ok = client.get("/api/status", headers={"Authorization": "Basic bWU6cHc="})
    assert ok.status_code == 200


def test_bad_thresholds(env):
    *_, conf = env
    conf.write_text(conf.read_text() + "\n[thresholds]\nwarning = 95\nhigh = 90\n")
    with pytest.raises(ConfigError):
        load_config(str(conf))


def test_reclaim_report_and_freeable_listing(env):
    cfg, store, mon, _ = env
    root = cfg.scan_path
    os.makedirs(os.path.join(root, "dl", "show"))
    os.makedirs(os.path.join(root, "media"))
    os.makedirs(os.path.join(root, ".cache", "x"))
    with open(os.path.join(root, "dl", "show", "e.mkv"), "wb") as fh:
        fh.write(b"x" * 300000)
    os.link(os.path.join(root, "dl", "show", "e.mkv"), os.path.join(root, "media", "e.mkv"))
    with open(os.path.join(root, ".cache", "x", "blob"), "wb") as fh:
        fh.write(b"y" * 200000)
    mon.scan_once()
    assert mon.scan_error is None
    client = create_app(cfg, store, mon).test_client()

    listing = client.get("/headroom/api/directories").get_json()["scan"]["listing"]
    dl = next(d for d in listing["directories"] if d["name"] == "dl")
    assert dl["freeable"] < 300000 <= dl["bytes"] + next(
        d["bytes"] for d in listing["directories"] if d["name"] == "media")

    rep = client.get("/headroom/api/reclaim").get_json()["report"]
    assert rep["leftovers"]["enabled"] is False
    assert [j["path"] for j in rep["junk"]] == [".cache"]
    assert rep["junk"][0]["freeable"] >= 200000
    assert rep["files"][0]["links"] == 2


def test_rescan_needs_header(env):
    cfg, store, mon, _ = env
    client = create_app(cfg, store, mon).test_client()
    assert client.post("/headroom/api/rescan").status_code == 400
    r = client.post("/headroom/api/rescan", headers={"X-Headroom": "1"})
    assert r.status_code in (200, 202)
    for _ in range(100):
        if not mon.scanning:
            break
        time.sleep(0.05)
    assert store.reclaim_report() is not None


def test_v11_dir_tree_gets_freeable_column(tmp_path):
    import sqlite3
    db = tmp_path / "h.db"
    con = sqlite3.connect(str(db))
    con.executescript(
        "CREATE TABLE dir_scan (id INTEGER PRIMARY KEY, ts INTEGER, root TEXT, "
        "total INTEGER, duration REAL);"
        "INSERT INTO dir_scan VALUES (1, 1, '/h', 5, 0.1);"
        "CREATE TABLE dir_tree (path TEXT PRIMARY KEY, parent TEXT, bytes INTEGER, "
        "nchild INTEGER);")
    con.commit(); con.close()
    store = Store(db)
    assert store.scan_info() is None  # rescan soon so the new figures appear
    store.save_scan("/h", 10, [("a", 5, 2)], 0.1, 7, {"ok": 1})
    assert store.dir_listing("", 5)["directories"][0]["freeable"] == 2
    assert store.reclaim_report() == {"ok": 1}


def test_poll_survives_storage_error_and_serves_live_reading(env, monkeypatch):
    import sqlite3
    cfg, store, mon, _ = env
    client = create_app(cfg, store, mon).test_client()

    # Seed an older 100% reading in the DB.
    G = 1024 ** 3
    store.add_reading(1000 * G, 1000 * G, ts=int(time.time()) - 3600)

    # Simulate SQLite failing with "database or disk is full" on write.
    real_add = store.add_reading
    def fail_add(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(store, "add_reading", fail_add)

    # poll_once must not raise, must record storage_error, and /api/status must
    # still serve the fresh 85% reading from memory.
    mon.poll_once()
    assert mon.last_error is None
    assert "disk is full" in (mon.storage_error or "")
    r = client.get("/headroom/api/status").get_json()
    assert r["reading"]["percent"] == 85.0
    assert "disk is full" in r["monitor"]["storage_error"]

    # Once disk space returns, the next poll saves normally and clears the error.
    monkeypatch.setattr(store, "add_reading", real_add)
    mon.poll_once()
    assert mon.storage_error is None
    assert store.latest_reading()["used"] == 850 * G


def test_rescan_also_polls_quota(env):
    cfg, store, mon, _ = env
    client = create_app(cfg, store, mon).test_client()
    assert store.latest_reading() is None

    r = client.post("/headroom/api/rescan", headers={"X-Headroom": "1"})
    assert r.status_code in (200, 202)
    assert store.latest_reading() is not None
    assert client.get("/headroom/api/status").get_json()["reading"]["percent"] == 85.0
    for _ in range(100):
        if not mon.scanning:
            break
        time.sleep(0.05)



def test_home_screen_icon_and_manifest_are_public(env):
    cfg, store, mon, _ = env
    cfg.username, cfg.password_hash = "me", generate_password_hash("pw")
    client = create_app(cfg, store, mon).test_client()
    assert client.get("/static/preview/icons/apple-touch-icon.png").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/static/preview/preview.js").status_code == 401
    root = client.get("/")
    assert root.status_code == 302
    assert root.headers["Location"].endswith("/login")
    assert "WWW-Authenticate" not in root.headers
