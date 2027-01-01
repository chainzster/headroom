import time
from types import SimpleNamespace

from headroom import replace


def wait_done(store, item_id, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        job = store.replace_jobs().get(item_id) or {}
        if job.get("state") not in ("queued", "searching", "swapping"):
            return job
        time.sleep(0.1)
    return store.replace_jobs().get(item_id) or {}


def test_background_swap_grabs_best_fixture_release(tmp_path, monkeypatch):
    from headroom.storage import Store
    store = Store(tmp_path / "headroom.db")
    monkeypatch.setattr(replace, "FIXTURE_SEARCH_SECONDS", 0)
    monkeypatch.setattr(replace.library, "source_of", lambda cfg: "fixture")
    monkeypatch.setattr(replace, "_entry", lambda item_id: {
        "id": item_id, "title": "Sample Film", "bytes": 20 * 1024 ** 3,
    })
    cfg = SimpleNamespace(base_url="/headroom", library_source="fixture")
    started = replace.start_background(cfg, store, ["movie-101"], swap=True)
    assert started["queued"] == ["movie-101"]
    job = wait_done(store, "movie-101")
    assert job["background"] is True
    assert job["state"] == "grabbed"
    assert job["saved_bytes"] > 0


def test_background_swap_records_reason_when_nothing_found(tmp_path, monkeypatch):
    from headroom.storage import Store
    store = Store(tmp_path / "headroom.db")
    monkeypatch.setattr(replace, "FIXTURE_SEARCH_SECONDS", 0)
    monkeypatch.setattr(replace, "search", lambda *a, **k: {
        "releases": [], "message": "No releases from indexers",
    })
    monkeypatch.setattr(replace, "_entry", lambda item_id: {"id": item_id, "title": "Lomu", "bytes": 1})
    cfg = SimpleNamespace(base_url="/headroom", library_source="fixture")
    replace.start_background(cfg, store, ["movie-2"], efficient=True)
    job = wait_done(store, "movie-2")
    assert job["state"] == "no_release"
    assert job["message"] == "No releases from indexers"


def test_push_uses_vapid_object(monkeypatch, tmp_path):
    from headroom import push
    seen = {}

    def fake_webpush(**kwargs):
        seen["key"] = kwargs["vapid_private_key"]
        class R:
            status_code = 201
        return R()

    monkeypatch.setattr(push, "webpush", fake_webpush)
    push.ensure_vapid(str(tmp_path))
    status = push.send_one(str(tmp_path), {
        "endpoint": "https://web.push.apple.com/x", "p256dh": "a", "auth": "b",
    }, {"title": "t"})
    assert status == 201
    assert not isinstance(seen["key"], str)


def test_connections_keep_wal_and_wait_longer(tmp_path):
    from headroom.storage import Store
    store = Store(tmp_path / "headroom.db")
    with store._connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000


def test_live_background_worker_activates_library_in_its_thread(tmp_path, monkeypatch):
    from headroom.preview import model
    from headroom.storage import Store

    store = Store(tmp_path / "headroom.db")
    entry = {"id": "movie-101", "title": "Sample Film", "bytes": 20 * 1024 ** 3}

    def activate(cfg, store=None):
        model.set_live(True)
        model.use_runtime(None, int(time.time()), {"entries": [entry]})
        return "live"

    monkeypatch.setattr(replace.library, "source_of", lambda cfg: "live")
    monkeypatch.setattr(replace.library, "activate", activate)
    notifications = []
    monkeypatch.setattr(replace.push, "deliver", lambda cfg, store, payload: notifications.append(payload))

    def search(cfg, item_id, **kwargs):
        found = replace._entry(item_id)
        return {"current_bytes": found["bytes"], "releases": [
            {"guid": "smaller", "indexer_id": 1, "bytes": 5 * 1024 ** 3,
             "saved_bytes": 15 * 1024 ** 3, "title": "Smaller"}]}

    def grab(cfg, store, item_id, guid, indexer_id, episodes=None):
        replace._entry(item_id)
        job = dict(store.replace_jobs()[item_id])
        job.update(state="grabbed", current_bytes=entry["bytes"], new_bytes=5 * 1024 ** 3)
        store.save_replace_job(item_id, job)

    monkeypatch.setattr(replace, "search", search)
    monkeypatch.setattr(replace, "grab", grab)
    cfg = SimpleNamespace(base_url="/headroom", library_source="live", origin="")
    activate(cfg, store)
    replace.start_background(cfg, store, ["movie-101"], swap=True)
    job = wait_done(store, "movie-101")
    assert job["state"] == "grabbed"
    replace.status(cfg, store)
    assert len(notifications) == 1
    assert notifications[0]["body"].startswith("Swapped Sample Film")


def test_browser_navigation_gets_loading_shell_then_page(tmp_path):
    from headroom.app import create_app
    from headroom.config import Config
    from headroom.monitor import Monitor
    from headroom.storage import Store

    cfg = Config(data_dir=str(tmp_path), library_source="fixture", base_url="/headroom")
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    client = app.test_client()
    for path in ("/", "/reclaim", "/oversized", "/reclaim/oversized", "/storage", "/fixes", "/activity", "/settings",
                 "/reclaim/older", "/reclaim/kept"):
        shell = client.get(path if path != "/" else "/", headers={"Sec-Fetch-Mode": "navigate"})
        assert shell.status_code == 200, path
        assert b"data-loading-shell" in shell.data, path
        full = client.get(path, headers={"X-Headroom-Page": "1", "Accept": "text/html"})
        assert full.status_code == 200, path
        assert b"data-loading-shell" not in full.data, path
        assert b'<main id="main"' in full.data, path


def test_display_report_tracks_scan_changes(tmp_path):
    from headroom.storage import Store

    store = Store(tmp_path / "headroom.db")
    store.save_scan("/media", 10, [], 1, 0, {"junk": [], "videos": [1], "mtimes": {"a": 1}, "subtrees": {"a": 1}})
    assert store.display_reclaim_report() == {"junk": [], "videos": [1]}
    assert store.reclaim_report()["mtimes"] == {"a": 1}
    with store._connect() as db:
        db.execute("DELETE FROM reclaim_display")
    assert store.display_reclaim_report() == {"junk": [], "videos": [1]}
    store.clear_scan()
    assert store.display_reclaim_report() is None
