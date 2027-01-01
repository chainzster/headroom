"""Tests for Reclaim/Oversized unification, sort icon, Settings disclosure, device deduplication, and phone skeleton nav."""

from __future__ import annotations

import textwrap

from werkzeug.security import generate_password_hash

from headroom.app import create_app
from headroom.config import load_config
from headroom.monitor import Monitor
from headroom.storage import Store


def _fixture_app(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        base_url = headroom/
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = fixture
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    return create_app(cfg, store, Monitor(cfg, store)), store


def test_oversized_inside_reclaim_and_kept_off_main_nav(tmp_path):
    app, _store = _fixture_app(tmp_path)
    client = app.test_client()

    # Main nav on Overview must NOT have top-level Oversized, Kept, or More.
    overview = client.get("/headroom/").get_data(as_text=True)
    nav_start = overview.index('<nav class="nav"')
    nav_end = overview.index("</nav>", nav_start)
    nav_html = overview[nav_start:nav_end]
    assert ">Oversized<" not in nav_html
    assert ">Kept<" not in nav_html
    assert ">More<" not in nav_html
    assert ">Settings<" in nav_html

    # Both /oversized and /reclaim/oversized render under Reclaim with tabs, poster, and type icon.
    for path in ("/headroom/oversized", "/headroom/reclaim/oversized"):
        html = client.get(path).get_data(as_text=True)
        assert 'data-page="reclaim"' in html
        assert 'data-reclaim-sub="oversized"' in html
        assert 'class="reclaim-tabs"' in html
        assert 'href="/headroom/reclaim/oversized" aria-current="page"' in html
        assert 'class="type-icon"' in html
        assert 'class="poster ' in html


def test_look_pages_use_reclaim_visual_elements_and_sort_arrows(tmp_path):
    app, _store = _fixture_app(tmp_path)
    client = app.test_client()

    # Sort icon uses up/down arrows rather than horizontal filter lines.
    reclaim = client.get("/headroom/reclaim").get_data(as_text=True)
    assert '<symbol id="i-sort" viewBox="0 0 24 24"><path d="M8 6v12' in reclaim

    older = client.get("/headroom/reclaim/older").get_data(as_text=True)
    assert 'class="poster ' in older
    assert 'class="type-icon"' in older
    assert 'class="badge"' in older

    dups = client.get("/headroom/reclaim/duplicates").get_data(as_text=True)
    if "data-duplicates" in dups:
        assert 'class="poster ' in dups
        assert 'class="type-icon"' in dups

    inc = client.get("/headroom/reclaim/incomplete").get_data(as_text=True)
    if "data-partials" in inc:
        assert "tile-other" in inc

    music = client.get("/headroom/reclaim/music").get_data(as_text=True)
    if "music files" in music and "Nothing here" not in music:
        assert "tile-music" in music


def test_settings_has_phone_more_items_and_collapsible_key_users(tmp_path):
    app, store = _fixture_app(tmp_path)
    store.save_setting("key_users", ["Nora", "Theo"])
    client = app.test_client()

    # /more redirects cleanly to /settings
    redir = client.get("/headroom/more")
    assert redir.status_code == 302
    assert redir.headers["Location"].endswith("/headroom/settings")

    html = client.get("/headroom/settings").get_data(as_text=True)
    assert "phone-settings-only" in html
    assert 'href="/headroom/storage"' in html
    assert 'data-theme-choice="system"' in html
    assert 'href="/headroom/reclaim/kept"' not in html
    assert 'data-key-users-disclose' in html
    assert "Nora, Theo" in html

    # Proper cog icon (not sun rays) for both #i-settings and #i-gear
    assert '<symbol id="i-settings" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65' in html
    assert '<symbol id="i-gear" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65' in html
    assert "M12 3.5v2.2M12 18.3v2.2" not in html

    # Section order inside <main>: Notifications first, Key users, Appearance, Sign-in, Files last
    main_html = html[html.index('<main id="main"'):]
    pos_notify = main_html.index('data-notify')
    pos_users = main_html.index('data-key-users-disclose')
    pos_appearance = main_html.index('>Appearance</h2>')
    pos_signin = main_html.index('data-auth-settings')
    pos_files = main_html.index('href="/headroom/storage"')
    assert pos_notify < pos_users < pos_appearance < pos_signin < pos_files

    # New section icons are used
    for icon_id in ("#i-bell", "#i-users", "#i-appearance", "#i-shield", "#i-storage"):
        assert f'href="{icon_id}"' in main_html


def test_settings_sign_out_card_is_last_when_auth_enabled(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        base_url = headroom/
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = fixture
        [auth]
        username = admin
        password_hash = {generate_password_hash("secret123")}
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))
    client = app.test_client()
    r = client.post("/headroom/api/auth/login", headers={"X-Forwarded-Proto": "https"},
                    json={"username": "admin", "password": "secret123"})
    assert r.status_code == 200
    html = client.get("/headroom/settings", headers={"X-Forwarded-Proto": "https"}).get_data(as_text=True)
    main_html = html[html.index('<main id="main"'):]
    pos_signin = main_html.index('data-auth-settings')
    pos_files = main_html.index('href="/headroom/storage"')
    pos_signout_card = main_html.index('settings-signout-row')
    assert pos_signin < pos_files < pos_signout_card
    for icon_id in ("#i-key", "#i-device", "#i-logout"):
        assert f'href="{icon_id}"' in main_html


def test_signed_in_devices_deduplicate_same_browser_and_ip(tmp_path):
    conf = tmp_path / "config.ini"
    conf.write_text(textwrap.dedent(f"""
        [server]
        port = 12345
        base_url = headroom/
        [directories]
        path = {tmp_path}
        [storage]
        data_dir = {tmp_path / 'data'}
        [library]
        source = fixture
        [auth]
        username = admin
        password_hash = {generate_password_hash("secret123")}
    """))
    cfg = load_config(str(conf))
    store = Store(cfg.db_path)
    app = create_app(cfg, store, Monitor(cfg, store))

    headers_chrome = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "203.0.113.5",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0",
    }
    headers_iphone = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "203.0.113.5",
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7) Safari/604.1",
    }

    # Logging in 3 times from the same Linux Chrome + IP leaves only 1 device row.
    for _ in range(3):
        c = app.test_client()
        r = c.post("/headroom/api/auth/login", headers=headers_chrome,
                   json={"username": "admin", "password": "secret123"})
        assert r.status_code == 200
    assert len(store.list_devices()) == 1

    # Logging in from a different browser/device (iPhone) keeps both distinct.
    c_iphone = app.test_client()
    r = c_iphone.post("/headroom/api/auth/login", headers=headers_iphone,
                      json={"username": "admin", "password": "secret123"})
    assert r.status_code == 200
    assert len(store.list_devices()) == 2


def test_loading_shell_renders_floating_capsule_nav_with_all_5_tabs(tmp_path):
    app, _store = _fixture_app(tmp_path)
    client = app.test_client()
    resp = client.get("/headroom/oversized", headers={"Sec-Fetch-Mode": "navigate"})
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "data-loading-shell" in html
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html
    assert 'name="apple-mobile-web-app-status-bar-style" content="black-translucent"' in html
    assert "color: inherit;" in html
    assert '<nav class="loading-bottom"' in html
    bottom_start = html.index('<nav class="loading-bottom"')
    bottom_end = html.index("</nav>", bottom_start)
    bottom_html = html[bottom_start:bottom_end]
    for label in ("Overview", "Reclaim", "Fixes", "Activity", "Settings"):
        assert f"<span>{label}</span>" in bottom_html
    assert "aria-current=\"page\"" in bottom_html
    assert 'class="nav-count"' in bottom_html
    assert "z-index: 20" in html  # skeleton-screen sits below nav (z-index: 25)
    assert "z-index: 25" in html


def test_reclaim_routes_set_is_section_active_on_main_nav(tmp_path):
    app, _store = _fixture_app(tmp_path)
    client = app.test_client()
    for path in ("/headroom/reclaim", "/headroom/reclaim/oversized", "/headroom/reclaim/older"):
        html = client.get(path).get_data(as_text=True)
        nav_start = html.index('<nav class="nav"')
        nav_end = html.index("</nav>", nav_start)
        nav_html = html[nav_start:nav_end]
        assert 'href="/headroom/reclaim" class="is-section-active"' in nav_html
