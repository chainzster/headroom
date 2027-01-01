"""Passkey (WebAuthn) + password authentication and persistent device sessions."""

from __future__ import annotations

import hashlib
import hmac
import logging
import posixpath
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import webauthn
from flask import Response, abort, g, jsonify, redirect, render_template, request, session, url_for
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from werkzeug.security import check_password_hash

from . import __version__
from .config import Config
from .storage import Store

log = logging.getLogger("headroom.auth")

COOKIE_NAME = "headroom_device"
COOKIE_MAX_AGE = 400 * 86400  # 400 days (browser upper cap), rolled forward daily
COOKIE_REFRESH_INTERVAL = 86400  # re-set cookie at most once per 24 hours
CHALLENGE_TTL = 300  # 5 minutes
_PASSWORD_SEM = threading.Semaphore(4)
_PASSKEY_LOCK = threading.Lock()
_CHALLENGE_LOCK = threading.Lock()
_CHALLENGES: Dict[str, Dict[str, Any]] = {}
_CHALLENGE_CAP = 1024

# Static assets allowed without authentication so the sign-in page renders cleanly.
PUBLIC_STATIC_FILES = frozenset({
    "preview/preview.css",
    "preview/auth.js",
})

PUBLIC_ENDPOINTS = frozenset({
    "healthz",
    "hook_sonarr",
    "hook_radarr",
    "hook_tautulli",
    "manifest",
    "login_page",
    "api_auth_login",
    "api_auth_passkey_login_options",
    "api_auth_passkey_login_verify",
})


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_device_token() -> str:
    # 32 random bytes -> 256 bits of entropy (43 base64url chars)
    return secrets.token_urlsafe(32)


def _trusted_proxy(req) -> bool:
    return req.remote_addr in ("127.0.0.1", "::1", None)


def _first_header(req, name: str) -> str:
    if not _trusted_proxy(req):
        return ""
    raw = req.headers.get(name) or ""
    if not raw:
        return ""
    return raw.split(",", 1)[0].strip()


def _rightmost_header(req, name: str) -> str:
    if not _trusted_proxy(req):
        return ""
    raw = req.headers.get(name) or ""
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts[-1] if parts else ""


def client_ip(req) -> str:
    forwarded = _rightmost_header(req, "X-Forwarded-For")
    if forwarded:
        return forwarded
    return req.remote_addr or "unknown"


def is_secure_request(req, cfg: Config) -> bool:
    if req.is_secure:
        return True
    proto = _first_header(req, "X-Forwarded-Proto").lower()
    if proto == "https":
        return True
    if (cfg.origin or "").lower().startswith("https://"):
        return True
    return False


def cookie_path(req, cfg: Config) -> str:
    root = (req.script_root or "").rstrip("/")
    return root if root else "/"


def app_root(req, cfg: Config) -> str:
    return (req.script_root or cfg.base_url or "").rstrip("/") + "/"


def _strip_port(host: str) -> str:
    host = (host or "").strip()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host
    if ":" in host:
        return host.split(":", 1)[0]
    return host


def resolve_rp_id(req, cfg: Config) -> str:
    if cfg.rp_id:
        return cfg.rp_id.strip().lower()
    host = _first_header(req, "X-Forwarded-Host") or req.host or "localhost"
    return _strip_port(host).lower() or "localhost"


def resolve_origin(req, cfg: Config) -> str:
    if cfg.origin:
        return cfg.origin.strip().rstrip("/")
    proto = _first_header(req, "X-Forwarded-Proto").lower()
    scheme = proto if proto in ("http", "https") else (req.scheme or "https")
    host = _first_header(req, "X-Forwarded-Host") or req.host or "localhost"
    if scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    elif scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    return f"{scheme}://{host}"


def safe_next_url(next_val: Optional[str], root: str) -> str:
    """Allow only same-origin relative paths under the app root (never open redirects)."""
    fallback = root or "/"
    if not next_val or not isinstance(next_val, str):
        return fallback
    candidate = next_val.strip()
    if not candidate or "\r" in candidate or "\n" in candidate or "\\" in candidate:
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        return fallback
    prefix = root.rstrip("/")
    if prefix and not (parts.path == prefix or parts.path.startswith(prefix + "/")):
        return fallback
    login_path = (prefix + "/login") if prefix else "/login"
    if parts.path == login_path:
        return fallback
    return candidate


def device_name_from_ua(user_agent: str) -> str:
    ua = user_agent or ""
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    if "Android" in ua:
        return "Android"
    os_name = ""
    if "Macintosh" in ua or "Mac OS" in ua:
        os_name = "Mac"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "CrOS" in ua:
        os_name = "Chromebook"
    elif "Linux" in ua:
        os_name = "Linux"

    browser = ""
    if "Edg/" in ua:
        browser = "Edge"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Chrome/" in ua or "CriOS/" in ua:
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"

    if os_name and browser:
        return f"{os_name} ({browser})"
    if os_name:
        return os_name
    if browser:
        return browser
    return "Browser"


def passkey_default_name(user_agent: str) -> str:
    ua = user_agent or ""
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    if "Android" in ua:
        return "Android"
    if "Macintosh" in ua or "Mac OS" in ua:
        return "Mac"
    if "Windows" in ua:
        return "Windows"
    if "CrOS" in ua:
        return "Chromebook"
    if "Linux" in ua:
        return "Linux"
    return "Passkey"


def set_device_cookie(resp: Response, raw_token: str, req, cfg: Config) -> None:
    resp.set_cookie(
        COOKIE_NAME,
        raw_token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=is_secure_request(req, cfg),
        samesite="Lax",
        path=cookie_path(req, cfg),
    )


def clear_device_cookie(resp: Response, req, cfg: Config) -> None:
    resp.delete_cookie(
        COOKIE_NAME,
        path=cookie_path(req, cfg),
        samesite="Lax",
        httponly=True,
        secure=is_secure_request(req, cfg),
    )


def verify_password(cfg: Config, username: str, password: str) -> bool:
    if not cfg.auth_enabled:
        return False
    user_ok = hmac.compare_digest(username or "", cfg.username)
    # Always run check_password_hash so username mismatch has the same timing.
    # Bound concurrent scrypt calls to cap RAM under parallel login floods.
    with _PASSWORD_SEM:
        pass_ok = check_password_hash(cfg.password_hash, password or "")
    return user_ok and pass_ok


def sync_credentials_fingerprint(cfg: Config, store: Store) -> None:
    """Revoke persistent device sessions if username or password_hash changed."""
    if not cfg.auth_enabled or store is None:
        return
    fp = hashlib.sha256(f"{cfg.username}:{cfg.password_hash}".encode("utf-8")).hexdigest()
    prev = store.setting("auth_fingerprint")
    if prev and prev != fp:
        store.delete_all_devices()
        log.info("Credentials changed; revoked existing device sessions")
    if prev != fp:
        store.save_setting("auth_fingerprint", fp)


class LoginRateLimiter:
    """Thread-safe per-IP exponential backoff for failed password logins."""

    def __init__(
        self,
        free_attempts: int = 3,
        base_delay: float = 2.0,
        max_delay: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._lock = threading.Lock()
        self._free = free_attempts
        self._base = base_delay
        self._max = max_delay
        self._clock = clock
        self._entries: Dict[str, Tuple[int, float]] = {}  # ip -> (fails, blocked_until)

    def check(self, ip: str) -> int:
        """Return seconds remaining if blocked, else 0."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(ip)
            if not entry:
                return 0
            _fails, until = entry
            if until > now:
                return max(1, int(until - now + 0.999))
            return 0

    def record_failure(self, ip: str) -> int:
        """Record a failed attempt and return the new backoff delay in seconds (0 if still within free attempts)."""
        now = self._clock()
        with self._lock:
            if len(self._entries) > 4096:
                self._entries = {k: v for k, v in self._entries.items() if v[1] > now}
                if len(self._entries) > 4096:
                    drop_count = len(self._entries) - 4096
                    oldest = sorted(self._entries.items(), key=lambda item: item[1][1])[:drop_count]
                    for k, _v in oldest:
                        self._entries.pop(k, None)
            fails, _until = self._entries.get(ip, (0, 0.0))
            fails += 1
            if fails > self._free:
                exp = min(fails - self._free - 1, 20)
                delay = min(self._max, self._base * (2 ** exp))
                self._entries[ip] = (fails, now + delay)
                return int(delay)
            self._entries[ip] = (fails, 0.0)
            return 0

    def reset(self, ip: str) -> None:
        with self._lock:
            self._entries.pop(ip, None)


def _store_challenge(challenge_b64: str, rp_id: str, origin: str, kind: str) -> str:
    now = time.time()
    token = secrets.token_urlsafe(24)
    with _CHALLENGE_LOCK:
        if len(_CHALLENGES) >= _CHALLENGE_CAP:
            expired = [k for k, v in _CHALLENGES.items() if v["exp"] < now]
            for k in expired:
                _CHALLENGES.pop(k, None)
            if len(_CHALLENGES) >= _CHALLENGE_CAP:
                oldest = sorted(_CHALLENGES.items(), key=lambda item: item[1]["exp"])[:len(_CHALLENGES) - _CHALLENGE_CAP + 1]
                for k, _v in oldest:
                    _CHALLENGES.pop(k, None)
        _CHALLENGES[token] = {
            "c": challenge_b64,
            "rp_id": rp_id,
            "origin": origin,
            "kind": kind,
            "exp": now + CHALLENGE_TTL,
        }
    return token


def _pop_challenge(token: Optional[str], kind: str) -> Optional[Dict[str, Any]]:
    if not token or not isinstance(token, str):
        return None
    now = time.time()
    with _CHALLENGE_LOCK:
        saved = _CHALLENGES.pop(token, None)
    if not saved or saved.get("kind") != kind or float(saved.get("exp") or 0) < now:
        return None
    return saved


def is_public_request(req) -> bool:
    ep = req.endpoint
    if ep in PUBLIC_ENDPOINTS:
        return True
    if ep == "static":
        raw = str((req.view_args or {}).get("filename", ""))
        if not raw or "\\" in raw or raw.startswith("/"):
            return False
        norm = posixpath.normpath(raw)
        if norm == ".." or norm.startswith("../") or "/../" in norm:
            return False
        if norm.startswith("preview/icons/") or norm in PUBLIC_STATIC_FILES:
            return True
    return False


def authenticate_request(
    req,
    cfg: Config,
    store: Store,
    now: Optional[int] = None,
    rate_limiter: Optional[LoginRateLimiter] = None,
) -> Optional[str]:
    """Return auth method ('cookie' or 'basic') if authenticated, else None.

    Sets g.device, g.auth_user, g.auth_method, and g.refresh_device_cookie / g.clear_device_cookie.
    """
    ts = int(time.time()) if now is None else int(now)
    raw_cookie = req.cookies.get(COOKIE_NAME)
    if raw_cookie:
        device = store.get_device_by_token_hash(hash_token(raw_cookie))
        if device is not None:
            if ts - int(device["last_seen_at"]) > COOKIE_MAX_AGE:
                store.delete_device(device["id"])
                g.clear_device_cookie = True
            else:
                g.device = device
                g.auth_user = cfg.username
                g.auth_method = "cookie"
                if ts - int(device["last_seen_at"]) >= COOKIE_REFRESH_INTERVAL:
                    store.touch_device(device["id"], client_ip(req), now=ts)
                    device["last_seen_at"] = ts
                    g.refresh_device_cookie = raw_cookie
                return "cookie"
        else:
            g.clear_device_cookie = True

    auth = req.authorization
    if auth and auth.username is not None and auth.password is not None:
        ip = client_ip(req)
        if rate_limiter is not None:
            wait = rate_limiter.check(ip)
            if wait > 0:
                g.auth_rate_limited = wait
                return None
        if verify_password(cfg, auth.username, auth.password):
            if rate_limiter is not None:
                rate_limiter.reset(ip)
            g.device = None
            g.auth_user = auth.username
            g.auth_method = "basic"
            return "basic"
        if rate_limiter is not None:
            rate_limiter.record_failure(ip)

    return None


def _is_api_or_asset_path(path: str) -> bool:
    return (
        path.startswith("/api/")
        or path.startswith("/art/")
        or path.startswith("/static/")
        or path == "/sw.js"
    )


def unauthenticated_response(req, cfg: Config) -> Response:
    wait = int(getattr(g, "auth_rate_limited", 0) or 0)
    if wait > 0:
        resp = jsonify({
            "error": f"Too many failed attempts. Try again in {wait}s.",
            "retry_after": wait,
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    if _is_api_or_asset_path(req.path):
        resp = jsonify({"error": "Authentication required"})
        resp.status_code = 401
        return resp
    root = app_root(req, cfg)
    full_path = (req.script_root or "") + (req.path or "/")
    if req.query_string:
        full_path = f"{full_path}?{req.query_string.decode('utf-8', 'ignore')}"
    target = safe_next_url(full_path, root)
    if target == root:
        return redirect(url_for("login_page"), code=302)
    return redirect(url_for("login_page", next=target), code=302)


def _get_or_create_user_id(store: Store) -> bytes:
    stored = store.setting("webauthn_user_id")
    if isinstance(stored, str) and stored:
        try:
            return base64url_to_bytes(stored)
        except Exception:
            pass
    raw = secrets.token_bytes(32)
    store.save_setting("webauthn_user_id", bytes_to_base64url(raw))
    return raw


def _csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def _json_dict() -> Dict[str, Any]:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _check_csrf() -> bool:
    sent = request.headers.get("X-CSRF-Token") or ""
    if not sent and request.is_json:
        sent = str(_json_dict().get("csrf") or "")
    if not sent:
        sent = str(request.form.get("csrf") or "")
    expected = session.get("csrf") or ""
    return bool(expected) and hmac.compare_digest(sent, expected)


def _rotate_csrf() -> str:
    token = secrets.token_urlsafe(32)
    session["csrf"] = token
    return token


def _fmt_date(ts: Optional[int]) -> str:
    if not ts:
        return "Never"
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone()
    return f"{dt.day} {dt.strftime('%b %Y')}"


def _fmt_relative(ts: Optional[int], now: Optional[int] = None) -> str:
    if not ts:
        return "Never"
    cur = int(time.time()) if now is None else int(now)
    diff = max(0, cur - int(ts))
    if diff < 120:
        return "Just now"
    if diff < 3600:
        return f"{diff // 60} min ago"
    if diff < 86400:
        hours = diff // 3600
        return f"{hours} hr ago" if hours == 1 else f"{hours} hrs ago"
    days = diff // 86400
    if days == 1:
        return "Yesterday"
    if days < 14:
        return f"{days} days ago"
    return _fmt_date(ts)


def public_passkeys(store: Store) -> List[Dict[str, Any]]:
    out = []
    for row in store.list_passkeys():
        out.append({
            "id": row["id"],
            "name": row["name"],
            "transports": row["transports"],
            "created_at": row["created_at"],
            "created_label": _fmt_date(row["created_at"]),
            "last_used_at": row["last_used_at"],
            "last_used_label": _fmt_relative(row["last_used_at"]) if row["last_used_at"] else "Never used",
        })
    return out


def public_devices(store: Store, current_device_id: Optional[str] = None) -> List[Dict[str, Any]]:
    out = []
    for row in store.list_devices():
        out.append({
            "id": row["id"],
            "name": row["name"],
            "ip": row["ip"],
            "created_at": row["created_at"],
            "created_label": _fmt_date(row["created_at"]),
            "last_seen_at": row["last_seen_at"],
            "last_seen_label": _fmt_relative(row["last_seen_at"]),
            "current": bool(current_device_id and row["id"] == current_device_id),
        })
    return out


def _issue_device_session(store: Store, req, cfg: Config) -> Tuple[str, Dict[str, Any]]:
    old_token = req.cookies.get(COOKIE_NAME)
    if old_token:
        existing = store.get_device_by_token_hash(hash_token(old_token))
        if existing:
            store.delete_device(existing["id"])
    raw_token = generate_device_token()
    ua = req.headers.get("User-Agent") or ""
    ip = client_ip(req)
    if ua:
        store.delete_devices_matching(ua, ip)
    device = store.create_device(
        token_hash=hash_token(raw_token),
        name=device_name_from_ua(ua),
        user_agent=ua,
        ip=ip,
    )
    return raw_token, device


def register_auth_routes(app, cfg: Config, store: Store, rate_limiter: LoginRateLimiter) -> None:
    @app.route("/login", methods=["GET"])
    def login_page():
        root = app_root(request, cfg)
        next_target = safe_next_url(request.args.get("next"), root)
        if not cfg.auth_enabled or authenticate_request(request, cfg, store) is not None:
            return redirect(next_target, code=302)
        ua = request.headers.get("User-Agent") or ""
        resp = Response(
            render_template(
                "preview/login.html",
                version=__version__,
                next_url=next_target,
                has_passkeys=store.passkey_count() > 0,
                default_passkey_name=passkey_default_name(ua),
            ),
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/auth/login", methods=["POST"])
    def api_auth_login():
        if not cfg.auth_enabled:
            return jsonify({"ok": False, "error": "Sign-in is not configured."}), 400
        ip = client_ip(request)
        wait = rate_limiter.check(ip)
        if wait > 0:
            resp = jsonify({
                "ok": False,
                "error": f"Too many failed attempts. Try again in {wait}s.",
                "retry_after": wait,
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(wait)
            return resp

        body = _json_dict()
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        if not verify_password(cfg, username, password):
            delay = rate_limiter.record_failure(ip)
            payload: Dict[str, Any] = {"ok": False, "error": "Incorrect username or password."}
            if delay > 0:
                payload["retry_after"] = delay
            return jsonify(payload), 401

        rate_limiter.reset(ip)
        raw_token, _device = _issue_device_session(store, request, cfg)
        csrf = _rotate_csrf()
        root = app_root(request, cfg)
        raw_next = body.get("next")
        next_target = safe_next_url(raw_next if isinstance(raw_next, str) else None, root)
        resp = jsonify({
            "ok": True,
            "next": next_target,
            "csrf": csrf,
            "offer_passkey": True,
        })
        set_device_cookie(resp, raw_token, request, cfg)
        return resp

    @app.route("/api/auth/passkey/login/options", methods=["POST"])
    def api_auth_passkey_login_options():
        if not cfg.auth_enabled:
            return jsonify({"error": "Sign-in is not configured."}), 400
        rp_id = resolve_rp_id(request, cfg)
        origin = resolve_origin(request, cfg)
        options = webauthn.generate_authentication_options(
            rp_id=rp_id,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        token = _store_challenge(bytes_to_base64url(options.challenge), rp_id, origin, "login")
        session["webauthn_auth_challenge_id"] = token
        return Response(webauthn.options_to_json(options), mimetype="application/json")

    @app.route("/api/auth/passkey/login/verify", methods=["POST"])
    def api_auth_passkey_login_verify():
        if not cfg.auth_enabled:
            return jsonify({"ok": False, "error": "Sign-in is not configured."}), 400
        ip = client_ip(request)
        wait = rate_limiter.check(ip)
        if wait > 0:
            resp = jsonify({
                "ok": False,
                "error": f"Too many failed attempts. Try again in {wait}s.",
                "retry_after": wait,
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(wait)
            return resp

        saved = _pop_challenge(session.pop("webauthn_auth_challenge_id", None), "login")
        if saved is None:
            return jsonify({"ok": False, "error": "Sign-in challenge expired. Please try again."}), 400

        body = _json_dict()
        cred = body.get("credential")
        if not isinstance(cred, dict):
            rate_limiter.record_failure(ip)
            return jsonify({"ok": False, "error": "Missing passkey credential."}), 400

        raw_id_b64 = cred.get("rawId") or cred.get("id") or ""
        try:
            raw_id = base64url_to_bytes(str(raw_id_b64))
        except Exception:
            rate_limiter.record_failure(ip)
            return jsonify({"ok": False, "error": "Invalid passkey identifier."}), 400

        with _PASSKEY_LOCK:
            passkey = store.get_passkey_by_credential_id(raw_id)
            if passkey is None:
                rate_limiter.record_failure(ip)
                return jsonify({"ok": False, "error": "Passkey not recognised."}), 401

            try:
                verified = webauthn.verify_authentication_response(
                    credential=cred,
                    expected_challenge=base64url_to_bytes(saved["c"]),
                    expected_rp_id=saved["rp_id"],
                    expected_origin=saved["origin"],
                    credential_public_key=passkey["public_key"],
                    credential_current_sign_count=passkey["sign_count"],
                    require_user_verification=True,
                )
            except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
                log.warning("Passkey authentication failed: %s", exc)
                rate_limiter.record_failure(ip)
                return jsonify({"ok": False, "error": "Passkey verification failed."}), 401

            store.update_passkey_usage(passkey["credential_id"], verified.new_sign_count)

        rate_limiter.reset(ip)
        raw_token, _device = _issue_device_session(store, request, cfg)
        _rotate_csrf()
        root = app_root(request, cfg)
        raw_next = body.get("next")
        next_target = safe_next_url(raw_next if isinstance(raw_next, str) else None, root)
        resp = jsonify({"ok": True, "next": next_target})
        set_device_cookie(resp, raw_token, request, cfg)
        return resp

    @app.route("/api/auth/passkey/register/options", methods=["POST"])
    def api_auth_passkey_register_options():
        if not _check_csrf():
            abort(400)
        if not cfg.auth_enabled:
            return jsonify({"error": "Set a password in config.ini before adding passkeys."}), 400
        rp_id = resolve_rp_id(request, cfg)
        origin = resolve_origin(request, cfg)
        existing = [
            PublicKeyCredentialDescriptor(id=row["credential_id"])
            for row in store.list_passkeys()
        ]
        options = webauthn.generate_registration_options(
            rp_id=rp_id,
            rp_name="Headroom",
            user_id=_get_or_create_user_id(store),
            user_name=cfg.username or "admin",
            user_display_name=cfg.username or "Headroom",
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=existing,
        )
        token = _store_challenge(bytes_to_base64url(options.challenge), rp_id, origin, "register")
        session["webauthn_reg_challenge_id"] = token
        return Response(webauthn.options_to_json(options), mimetype="application/json")

    @app.route("/api/auth/passkey/register/verify", methods=["POST"])
    def api_auth_passkey_register_verify():
        if not _check_csrf():
            abort(400)
        if not cfg.auth_enabled:
            return jsonify({"ok": False, "error": "Set a password in config.ini before adding passkeys."}), 400
        saved = _pop_challenge(session.pop("webauthn_reg_challenge_id", None), "register")
        if saved is None:
            return jsonify({"ok": False, "error": "Registration challenge expired. Please try again."}), 400

        body = _json_dict()
        cred = body.get("credential")
        if not isinstance(cred, dict):
            return jsonify({"ok": False, "error": "Missing passkey credential."}), 400

        try:
            verified = webauthn.verify_registration_response(
                credential=cred,
                expected_challenge=base64url_to_bytes(saved["c"]),
                expected_rp_id=saved["rp_id"],
                expected_origin=saved["origin"],
                require_user_presence=True,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
            log.warning("Passkey registration failed: %s", exc)
            return jsonify({"ok": False, "error": "Could not verify that passkey."}), 400

        if store.get_passkey_by_credential_id(verified.credential_id) is not None:
            return jsonify({"ok": False, "error": "That passkey is already registered."}), 409

        resp_obj = cred.get("response") if isinstance(cred.get("response"), dict) else {}
        transports = resp_obj.get("transports") if isinstance(resp_obj.get("transports"), list) else []
        ua = request.headers.get("User-Agent") or ""
        name = str(body.get("name") or "").strip()[:60] or passkey_default_name(ua)
        try:
            row = store.add_passkey(
                credential_id=verified.credential_id,
                public_key=verified.credential_public_key,
                sign_count=verified.sign_count,
                transports=transports,
                name=name,
            )
        except sqlite3.IntegrityError:
            return jsonify({"ok": False, "error": "That passkey is already registered."}), 409
        return jsonify({
            "ok": True,
            "passkey": {
                "id": row["id"],
                "name": row["name"],
                "created_at": row["created_at"],
                "created_label": _fmt_date(row["created_at"]),
                "last_used_at": None,
                "last_used_label": "Never used",
            },
            "passkeys": public_passkeys(store),
        })

    @app.route("/api/auth/logout", methods=["POST"])
    def api_auth_logout():
        if not _check_csrf():
            abort(400)
        device = getattr(g, "device", None)
        if device is not None:
            store.delete_device(device["id"])
        session.clear()
        resp = jsonify({"ok": True, "redirect": url_for("login_page")})
        clear_device_cookie(resp, request, cfg)
        return resp

    @app.route("/api/auth/state", methods=["GET"])
    def api_auth_state():
        device = getattr(g, "device", None)
        current_id = device["id"] if device else None
        return jsonify({
            "auth_enabled": cfg.auth_enabled,
            "passkeys": public_passkeys(store),
            "devices": public_devices(store, current_id),
            "current_device_id": current_id,
        })

    @app.route("/api/auth/passkeys/<passkey_id>", methods=["PATCH", "DELETE"])
    def api_auth_passkey_item(passkey_id: str):
        if not _check_csrf():
            abort(400)
        if request.method == "DELETE":
            if not store.delete_passkey(passkey_id):
                return jsonify({"ok": False, "error": "Passkey not found."}), 404
            return jsonify({"ok": True, "passkeys": public_passkeys(store)})
        body = _json_dict()
        name = str(body.get("name") or "").strip()[:60]
        if not name:
            return jsonify({"ok": False, "error": "Name cannot be empty."}), 400
        if not store.rename_passkey(passkey_id, name):
            return jsonify({"ok": False, "error": "Passkey not found."}), 404
        return jsonify({"ok": True, "passkeys": public_passkeys(store)})

    @app.route("/api/auth/devices/<device_id>", methods=["DELETE"])
    def api_auth_device_item(device_id: str):
        if not _check_csrf():
            abort(400)
        if not store.delete_device(device_id):
            return jsonify({"ok": False, "error": "Device not found."}), 404
        current = getattr(g, "device", None)
        signed_out_self = bool(current and current["id"] == device_id)
        payload: Dict[str, Any] = {
            "ok": True,
            "signed_out_self": signed_out_self,
            "devices": public_devices(store, None if signed_out_self else (current["id"] if current else None)),
        }
        if signed_out_self:
            payload["redirect"] = url_for("login_page")
            session.clear()
        resp = jsonify(payload)
        if signed_out_self:
            clear_device_cookie(resp, request, cfg)
        return resp

    @app.route("/api/auth/devices/revoke-others", methods=["POST"])
    def api_auth_devices_revoke_others():
        if not _check_csrf():
            abort(400)
        current = getattr(g, "device", None)
        if current is not None:
            removed = store.delete_other_devices(current["id"])
            current_id = current["id"]
        else:
            removed = store.delete_all_devices()
            current_id = None
        return jsonify({
            "ok": True,
            "removed": removed,
            "devices": public_devices(store, current_id),
        })
