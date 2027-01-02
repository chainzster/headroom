"""Flask application: one HTML page plus a small JSON API."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import logging
import threading
import time
from typing import Optional

import os
import secrets
import tempfile

from flask import Flask, Response, g, jsonify, request, send_from_directory

from . import __version__, auth as auth_mod, library
from .config import Config
from .monitor import Monitor
from .redact import install as install_redaction
from .storage import Store

log = logging.getLogger("headroom.app")

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "1y": 365 * 86400}


class PrefixMiddleware:
    """Serve the app under a base URL (e.g. /headroom) behind a reverse proxy.

    Ultra.cc's Nginx passes the full path through (`proxy_pass` without a URI),
    so the prefix is moved from PATH_INFO into SCRIPT_NAME. Requests that
    arrive without the prefix (e.g. direct access on the port) still work.
    """

    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if self.prefix and (path == self.prefix or path.startswith(self.prefix + "/")):
            environ["SCRIPT_NAME"] = self.prefix
            environ["PATH_INFO"] = path[len(self.prefix):]
        return self.app(environ, start_response)


def level_for(percent: Optional[float], cfg: Config) -> str:
    if percent is None:
        return "unknown"
    if percent >= cfg.critical:
        return "critical"
    if percent >= cfg.high:
        return "high"
    if percent >= cfg.warning:
        return "warning"
    return "ok"


def _quick_nav_counts(cfg: Config, store: Store, monitor: Monitor) -> tuple[int, int]:
    """Return (fixes_count, activity_count) quickly without loading full library payloads."""
    fixes_count = 0
    activity_count = 0
    try:
        from . import activity, fixes
        from .preview import model

        mode = library.source_of(cfg)
        if mode != "live":
            found = fixes.apply_user_state(
                fixes.fixture_fixes(),
                set(fixes._FIXTURE_RESOLVED),
                dict(fixes._FIXTURE_MATCHES),
                dict(fixes._FIXTURE_IGNORED),
            )
            fixes_count = int(found.get("fixable") or 0)
        else:
            view = model._RUNTIME.get("view")
            raw_fixes = view.get("library_fixes") if isinstance(view, dict) else None
            if raw_fixes:
                meta = store.library_meta() or {} if store is not None else {}
                synced_at = int(meta.get("synced_at") or 0)
                resolved: set[str] = set()
                matches: dict = {}
                ignored: dict = {}
                if store is not None:
                    res_map = store.fix_resolved()
                    resolved = {k for k, v in res_map.items() if int(v or 0) >= synced_at}
                    matches = store.fix_matches()
                    ignored = dict(store.fix_ignored() or {})
                    for kid in library.load_keeps(cfg, store) or []:
                        ignored.setdefault(str(kid), {"id": str(kid)})
                found = fixes.apply_user_state(raw_fixes, resolved, matches, ignored)
                fixes_count = int(found.get("fixable") or 0)
        snap = activity.snapshot(cfg, store, monitor, mode=mode, state="ready")
        activity_count = int(snap.get("in_progress_count") or 0)
    except Exception:
        log.debug("Could not compute loading shell badge counts", exc_info=True)
    return fixes_count, activity_count


def create_app(cfg: Config, store: Store, monitor: Monitor) -> Flask:
    app = Flask(__name__)
    app.config["JSON_SORT_KEYS"] = False
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_PATH"] = cfg.base_url or "/"
    os.makedirs(cfg.data_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(cfg.data_dir, 0o700)
    except OSError:
        pass
    app.secret_key = _secret_key(cfg)
    rate_limiter = auth_mod.LoginRateLimiter()
    app.config["HEADROOM_RATE_LIMITER"] = rate_limiter
    if cfg.auth_enabled:
        auth_mod.sync_credentials_fingerprint(cfg, store)
    from .push import ensure_vapid
    vapid = ensure_vapid(cfg.data_dir)
    install_redaction(list(cfg.secrets()) + [vapid["private_pem"], app.secret_key])
    library.prime_saved_view(cfg, store)
    library.start_warm(cfg, store)

    @app.before_request
    def require_auth():
        if not cfg.auth_enabled or auth_mod.is_public_request(request):
            return None
        if auth_mod.authenticate_request(request, cfg, store, rate_limiter=rate_limiter) is not None:
            return None
        return auth_mod.unauthenticated_response(request, cfg)

    @app.before_request
    def loading_shell():
        """Return skeletons immediately for browser navigations; fetch the page next."""
        if request.method != "GET" or request.headers.get("X-Headroom-Page") == "1":
            return None
        if request.args.get("_full") == "1":
            return None
        titles = {
            "preview.overview": ("Overview", "overview"),
            "preview.reclaim": ("Reclaim", "reclaim"),
            "preview.reclaim_never": ("Never watched", "reclaim"),
            "preview.fixes_page": ("Library fixes", "fixes"),
            "preview.activity_page": ("Activity", "activity"),
            "preview.activity_detail": ("Activity", "activity"),
            "preview.settings": ("Settings", "settings"),
            "preview.oversized": ("Oversized", "reclaim"),
            "preview.storage": ("Files", "storage"),
            "preview.reclaim_look": ("Reclaim", "reclaim"),
            "preview.reclaim_kept": ("Kept", "reclaim"),
        }
        page = titles.get(request.endpoint)
        if not page:
            return None
        if request.endpoint == "preview.reclaim" and request.args.get("view") == "never":
            return None
        if request.endpoint == "preview.activity_detail":
            entry_kind = ((request.view_args or {}).get("entry_kind") or "").strip().lower()
            if entry_kind not in ("swap", "delete"):
                return None
        if request.endpoint == "preview.reclaim_look":
            from .preview import LOOK_SUB, LOOK_VIEWS
            kind = (request.view_args or {}).get("kind")
            if kind not in LOOK_VIEWS and kind not in LOOK_SUB.values():
                return None
        navigation = request.headers.get("Sec-Fetch-Mode") == "navigate"
        accepts_html = "text/html" in (request.headers.get("Accept") or "")
        if not navigation and not accepts_html:
            return None
        from flask import render_template
        fixes_count, activity_count = _quick_nav_counts(cfg, store, monitor)
        return render_template("preview/loading.html", loading_title=page[0],
                               loading_kind=page[1], initial_skeleton=True,
                               loading_fixes_count=fixes_count,
                               loading_activity_count=activity_count)

    @app.after_request
    def no_cache(resp):
        refresh_token = getattr(g, "refresh_device_cookie", None)
        if refresh_token:
            auth_mod.set_device_cookie(resp, refresh_token, request, cfg)
        elif getattr(g, "clear_device_cookie", False) and not request.path.startswith("/api/auth/login") and not request.path.startswith("/api/auth/passkey/login"):
            auth_mod.clear_device_cookie(resp, request, cfg)
        if auth_mod.is_secure_request(request, cfg):
            raw_cookies = resp.headers.getlist("Set-Cookie")
            if any(c.startswith("session=") and "Secure" not in c for c in raw_cookies):
                updated = [
                    (c + "; Secure") if (c.startswith("session=") and "Secure" not in c) else c
                    for c in raw_cookies
                ]
                resp.headers.remove("Set-Cookie")
                for c in updated:
                    resp.headers.add("Set-Cookie", c)
        if request.path.startswith("/api/") or request.path == "/login":
            resp.headers["Cache-Control"] = "no-store"
        elif request.path.startswith("/static/"):
            if resp.status_code >= 400:
                resp.headers["Cache-Control"] = "no-store"
            elif request.args.get("v") == asset_version:
                resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
            else:
                resp.headers["Cache-Control"] = "no-cache"
        elif request.path in ("/sw.js", "/manifest.webmanifest"):
            resp.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
        elif resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
            resp.vary.add("X-Headroom-Page")
            resp.vary.add("Accept")
            resp.vary.add("Sec-Fetch-Mode")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    def _app_root():
        return (request.script_root or cfg.base_url or "").rstrip("/") + "/"

    @app.route("/manifest.webmanifest")
    def manifest():
        root = _app_root()
        icon = lambda name: root + "static/preview/icons/" + name
        payload = {
            "name": "Headroom",
            "short_name": "Headroom",
            "start_url": root,
            "scope": root,
            "display": "standalone",
            "background_color": "#f2f2f7",
            "theme_color": "#f2f2f7",
            "icons": [
                {"src": icon("icon-180.png"), "sizes": "180x180", "type": "image/png", "purpose": "any"},
                {"src": icon("icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": icon("icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": icon("icon-maskable-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
                {"src": icon("icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        }
        resp = jsonify(payload)
        resp.headers["Content-Type"] = "application/manifest+json"
        return resp

    # Compute once per process: every deployment restarts the service.
    digest = hashlib.sha256()
    package = Path(__file__).resolve().parent
    for folder_name in ("static", "templates"):
        folder = package / folder_name
        for file in sorted(folder.rglob("*")):
            if file.is_file():
                digest.update(file.relative_to(package).as_posix().encode("utf-8"))
                digest.update(b"\0")
                digest.update(file.read_bytes())
    asset_version = digest.hexdigest()[:16]
    app.config["HEADROOM_ASSET_VERSION"] = asset_version

    @app.url_defaults
    def version_static_assets(endpoint, values):
        if endpoint == "static" and "filename" in values:
            values.setdefault("v", asset_version)

    @app.route("/sw.js")
    def service_worker():
        source = (package / "static" / "preview" / "sw.js").read_text(encoding="utf-8")
        source = source.replace("__HEADROOM_ASSET_VERSION__", asset_version)
        resp = Response(source, content_type="application/javascript")
        resp.headers["Service-Worker-Allowed"] = _app_root()
        return resp

    @app.route("/api/status")
    def status():
        latest = store.latest_reading()
        if monitor.last_reading is not None and monitor.last_reading_ts is not None:
            if latest is None or monitor.last_reading_ts >= latest["ts"]:
                latest = {
                    "ts": monitor.last_reading_ts,
                    "used": monitor.last_reading.used,
                    "total": monitor.last_reading.total,
                }
        payload = {
            "thresholds": {"warning": cfg.warning, "high": cfg.high,
                           "critical": cfg.critical},
            "poll_interval": cfg.poll_interval,
            "monitor": monitor.status(),
            "reading": None,
            "level": "unknown",
            "change": {},
        }
        if latest:
            used, total = latest["used"], latest["total"]
            percent = used / total * 100 if total else None
            payload["reading"] = {
                "ts": latest["ts"], "used": used, "total": total,
                "free": max(total - used, 0),
                "percent": round(percent, 2) if percent is not None else None,
            }
            payload["level"] = level_for(percent, cfg)
            now = int(time.time())
            for key, span in (("24h", 86400), ("7d", 7 * 86400)):
                past = store.reading_near(now - span)
                # Only report a change if the history actually covers most of the span.
                if past and past["ts"] < latest["ts"] and \
                        latest["ts"] - past["ts"] >= span * 0.9:
                    payload["change"][key] = used - past["used"]
        return jsonify(payload)

    @app.route("/api/history")
    def history():
        rng = request.args.get("range", "7d")
        if rng not in RANGES:
            rng = "7d"
        rows = store.history(int(time.time()) - RANGES[rng])
        return jsonify({"range": rng, "points": [list(r) for r in rows]})

    @app.route("/api/directories")
    def directories():
        path = request.args.get("path", "").strip("/")
        info = store.scan_info()
        listing = store.dir_listing(path, cfg.top_n) if info else None
        if info and listing is None and path:
            # The folder vanished in a newer scan: fall back to the top level.
            listing = store.dir_listing("", cfg.top_n)
        if info:
            info["listing"] = listing
        return jsonify({
            "scan": info,
            "enabled": cfg.scan_enabled,
            "scanning": monitor.scanning,
            "error": monitor.scan_error,
            "interval": cfg.scan_interval,
        })

    @app.route("/api/reclaim")
    def reclaim():
        return jsonify({
            "scan": store.scan_info(),
            "enabled": cfg.scan_enabled,
            "scanning": monitor.scanning,
            "report": store.reclaim_report(),
        })

    @app.route("/api/rescan", methods=["POST"])
    def rescan():
        # A custom header can't be sent cross-site without a CORS preflight,
        # so another web page can't make your browser start scans.
        if request.headers.get("X-Headroom") != "1":
            return jsonify({"error": "missing X-Headroom header"}), 400
        monitor.poll_once()
        if not cfg.scan_enabled:
            return jsonify({"error": "directory scanning is disabled"}), 409
        started = monitor.rescan()
        return jsonify({"started": started, "scanning": True}), 202 if started else 200

    @app.route("/healthz")
    def healthz():
        return jsonify({"ok": monitor.last_error is None, "version": __version__})

    def _hook_token_ok():
        expected = cfg.library_webhook_token or ""
        if not expected:
            return False
        sent = (request.args.get("token") or request.headers.get("X-Headroom-Token")
                or "")
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            sent = sent or auth.split(" ", 1)[1].strip()
        return bool(sent) and hmac.compare_digest(sent, expected)

    hook_lock = threading.Lock()
    hook_pending: set[str] = set()
    hook_running = False

    def _hook(source):
        nonlocal hook_running
        if not cfg.library_webhook_token:
            return jsonify({"error": "webhook token is not configured"}), 404
        if not _hook_token_ok():
            return jsonify({"error": "bad webhook token"}), 403
        library.mark_dirty(store, source)
        start = False
        with hook_lock:
            hook_pending.add(source)
            if not hook_running:
                hook_running = True
                start = True
        if start:
            threading.Thread(
                target=_hook_worker,
                name="hook-worker", daemon=True,
            ).start()
        return jsonify({"ok": True, "source": source}), 202

    def _hook_worker():
        nonlocal hook_running
        while True:
            with hook_lock:
                if not hook_pending:
                    hook_running = False
                    return
                source = hook_pending.pop()
            try:
                library.targeted(cfg, store, source)
            except Exception:
                log.exception("Webhook sync failed")

    @app.route("/hooks/sonarr", methods=["POST"])
    def hook_sonarr():
        return _hook("sonarr")

    @app.route("/hooks/radarr", methods=["POST"])
    def hook_radarr():
        return _hook("radarr")

    @app.route("/hooks/tautulli", methods=["POST"])
    def hook_tautulli():
        return _hook("tautulli")

    auth_mod.register_auth_routes(app, cfg, store, rate_limiter)
    from .preview import bp as preview_bp, register_redirects
    app.register_blueprint(preview_bp)
    register_redirects(app)
    app.config["HEADROOM_CFG"] = cfg
    app.config["HEADROOM_STORE"] = store
    app.config["HEADROOM_MONITOR"] = monitor

    app.wsgi_app = PrefixMiddleware(app.wsgi_app, cfg.base_url)
    return app


def _secret_key(cfg: Config) -> str:
    folder = cfg.data_dir
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, "session.key")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
            if value:
                return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".session.key.", dir=folder)
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return value
