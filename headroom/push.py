"""Web Push subscriptions and VAPID keys.

The private key is created once, stored with mode 0600, and never logged.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

log = logging.getLogger("headroom.push")

VAPID_NAME = "vapid.json"
_LOCK = threading.Lock()
_CACHE: Dict[str, Dict[str, str]] = {}


def vapid_path(data_dir: str) -> Path:
    return Path(data_dir) / VAPID_NAME


def ensure_vapid(data_dir: str) -> Dict[str, str]:
    """Return the persisted VAPID keypair, creating it on first run."""
    folder = str(Path(data_dir))
    with _LOCK:
        cached = _CACHE.get(folder)
        if cached:
            return cached
        path = vapid_path(folder)
        if path.is_file():
            keys = _read_keys(path)
            _chmod_private(path)
            _CACHE[folder] = keys
            return keys
        keys = _generate_keys()
        _write_keys(path, keys)
        _CACHE[folder] = keys
        log.info("Created Web Push keys")
        return keys


def public_key(data_dir: str) -> str:
    return ensure_vapid(data_dir)["public_key"]


def private_pem(data_dir: str) -> str:
    return ensure_vapid(data_dir)["private_pem"]


def _generate_keys() -> Dict[str, str]:
    vapid = Vapid()
    vapid.generate_keys()
    raw = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    public = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    pem = vapid.private_pem()
    if isinstance(pem, bytes):
        pem = pem.decode("ascii")
    return {"public_key": public, "private_pem": pem}


def _read_keys(path: Path) -> Dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    public = str(data.get("public_key") or "")
    pem = str(data.get("private_pem") or "")
    if not public or "PRIVATE KEY" not in pem:
        raise ValueError("Web Push keys are unreadable")
    return {"public_key": public, "private_pem": pem}


def _write_keys(path: Path, keys: Dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(keys, fh)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _chmod_private(path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def validate_endpoint(url: str) -> Optional[str]:
    """Return an error message if a Web Push endpoint URL is unsafe, else None."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    text = str(url or "").strip()
    if not text:
        return "Push endpoint is empty."
    if len(text) > 2048:
        return "Push endpoint URL is too long."
    parts = urlsplit(text)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return "Push endpoint must be a valid https:// URL."
    host = parts.hostname.strip().lower().strip("[]")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "Push endpoint host is not allowed."
    try:
        addr = ipaddress.ip_address(host)
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return "Push endpoint address is not allowed."
        return None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return None
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return "Push endpoint address is not allowed."
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return "Push endpoint address is not allowed."
    return None


def send_one(data_dir: str, subscription: Dict[str, Any], payload: Dict[str, Any], subject: str = "") -> int:
    """Send one notification. Returns the HTTP status, or 0 on a transport error."""
    endpoint = str(subscription.get("endpoint") or "")
    bad = validate_endpoint(endpoint)
    if bad:
        log.warning("Refusing Web Push endpoint: %s", bad)
        return 0
    info = {
        "endpoint": endpoint,
        "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
    }
    try:
        response = webpush(
            subscription_info=info,
            data=json.dumps(payload),
            # pywebpush reads a PEM string as base64 DER and fails before sending.
            # A Vapid object built from the stored PEM signs correctly.
            vapid_private_key=Vapid.from_pem(private_pem(data_dir).encode("utf-8")),
            vapid_claims={"sub": subject or "https://github.com/antonyede/headroom"},
            ttl=86400,
            timeout=15,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            return int(status)
        reason = ""
        try:
            reply = getattr(getattr(exc, "response", None), "json", lambda: {})()
            if isinstance(reply, dict):
                reason = str(reply.get("reason") or reply.get("error") or "")[:100]
        except Exception:
            pass
        log.warning("Web Push failed with status %s%s", status or "unknown", (": " + reason) if reason else "")
        return int(status or 0)
    except Exception as exc:
        log.warning("Web Push failed: %s: %s", type(exc).__name__, str(exc)[:200])
        return 0
    status = getattr(response, "status_code", 201)
    return int(status or 201)


def deliver(cfg, store, payload: Dict[str, Any], sender=None) -> int:
    """Send `payload` to every stored subscription. Drop endpoints that return 404 or 410."""
    if sender is None:
        # Apple rejects VAPID subjects such as mailto:headroom@localhost.
        origin = str(getattr(cfg, "origin", "") or "").rstrip("/")
        subject = origin if origin.startswith("https://") and "localhost" not in origin and "127.0.0.1" not in origin else "https://github.com/antonyede/headroom"
        sender = lambda data_dir, row, body: send_one(data_dir, row, body, subject=subject)
    sent = 0
    for row in store.list_push_subscriptions():
        status = sender(cfg.data_dir, row, payload)
        if status in (404, 410):
            store.delete_push_subscription(row["endpoint"])
            log.info("Removed a Web Push subscription the service no longer accepts")
            continue
        if 200 <= int(status or 0) < 300:
            sent += 1
    return sent


def device_label(user_agent: str) -> str:
    text = user_agent or ""
    if "iPhone" in text:
        return "iPhone"
    if "iPad" in text:
        return "iPad"
    if "Android" in text:
        return "Android"
    if "Macintosh" in text or "Mac OS" in text:
        return "Mac"
    if "Windows" in text:
        return "Windows"
    if "Linux" in text:
        return "Linux"
    return "This device"


def public_devices(store, current_endpoint: Optional[str] = None) -> List[Dict[str, Any]]:
    devices = []
    for row in store.list_push_subscriptions():
        devices.append({
            "id": row["id"],
            "label": row.get("label") or "This device",
            "created_at": row.get("created_at"),
            "current": bool(current_endpoint) and row["endpoint"] == current_endpoint,
        })
    return devices


def now() -> int:
    return int(time.time())
