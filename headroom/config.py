"""Configuration loading.

The configuration file is a plain INI file (read with the standard library's
configparser) so that no extra dependency is needed to parse it.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

DEFAULT_CONFIG_PATH = "~/.config/headroom/config.ini"


class ConfigError(ValueError):
    """Raised when the configuration file is missing or invalid."""


@dataclass
class Config:
    # [server]
    host: str = "127.0.0.1"
    port: int = 8080
    base_url: str = ""
    # [monitor]
    poll_interval: int = 300
    retention_days: int = 365
    quota_command: str = "quota -s"
    filesystem: str = ""
    # [thresholds]
    warning: float = 80.0
    high: float = 90.0
    critical: float = 95.0
    # [directories]
    scan_enabled: bool = True
    scan_path: str = "~"
    scan_interval: int = 21600
    scan_timeout: int = 1800
    top_n: int = 15
    scan_depth: int = 4
    exclude: List[str] = field(default_factory=list)
    # [reclaim]
    largest_files: int = 25
    duplicate_min_mb: int = 100
    junk_defaults: bool = True
    junk: List[str] = field(default_factory=list)
    # [replace]
    stall_start_hours: float = 24.0
    stall_progress_hours: float = 48.0
    # [transmission]
    tr_enabled: bool = False
    tr_url: str = ""
    tr_username: str = ""
    tr_password: str = ""
    tr_download_dirs: List[str] = field(default_factory=list)
    # [storage]
    data_dir: str = "~/.local/share/headroom"
    # [auth]
    username: str = ""
    password_hash: str = ""
    rp_id: str = ""
    origin: str = ""
    # [tautulli] [sonarr] [radarr] read-only library sources, also used to delete.
    tautulli_url: str = ""
    tautulli_api_key: str = ""
    tautulli_db_path: str = ""
    plex_db_path: str = ""
    plex_token: str = ""
    plex_server_url: str = ""
    radarr_root_folder: str = ""
    radarr_quality_profile: str = ""
    sonarr_url: str = ""
    sonarr_api_key: str = ""
    radarr_url: str = ""
    radarr_api_key: str = ""
    # [library] fixture keeps the sample data; live reads the services above.
    library_source: str = "auto"
    library_cache_seconds: int = 180
    library_sync_seconds: int = 900
    library_full_sync_seconds: int = 21600
    library_refresh_seconds: int = 60
    library_hourly_seconds: int = 3600
    library_ui_seconds: int = 900
    library_reconcile_at: str = "04:00"
    library_webhook_token: str = ""
    library_metadata_budget: int = 30
    library_history_pages: int = 3
    library_history_page_size: int = 50
    library_history_backfill_size: int = 5000
    library_history_window_start: str = "00:00"
    library_history_window_end: str = "07:00"
    library_metadata_retry_days: int = 7
    library_path_map: List[Tuple[str, str]] = field(default_factory=list)
    library_current_season: str = ""
    h264_min_gb: float = 2.0
    h264_min_saving_gb: float = 1.0
    h264_min_ratio: float = 0.30
    # [links] optional addresses for Plex and Transmission menus.
    plex_url: str = ""
    plex_server_id: str = ""
    transmission_url: str = ""
    # Where the config was loaded from (informational only).
    source: Optional[str] = None

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "headroom.db"

    @property
    def log_path(self) -> Path:
        return Path(self.data_dir) / "headroom.log"

    @property
    def auth_enabled(self) -> bool:
        return bool(self.username and self.password_hash)

    @property
    def delete_allowed(self) -> bool:
        """Deletion stays off until a login password is configured."""
        return bool(self.password_hash)

    def secrets(self) -> List[str]:
        return [s for s in (
            self.tautulli_api_key, self.sonarr_api_key, self.radarr_api_key,
            self.tr_password, self.password_hash, self.library_webhook_token, self.plex_token,
        ) if s]


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(os.path.expandvars(path)))


def normalise_base_url(value: str) -> str:
    """Return the base URL as '' or '/something' (no trailing slash)."""
    value = (value or "").strip().strip("/")
    return "/" + value if value else ""


def _split(value: str) -> List[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def _clock(value: str) -> bool:
    parts = (value or "").split(":")
    if len(parts) != 2:
        return False
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


def _path_map(value: str) -> List[Tuple[str, str]]:
    pairs = []
    for item in _split(value or ""):
        if "=" not in item:
            raise ConfigError("[library] path_map entries must look like /plex/prefix=/manager/prefix")
        src, dst = item.split("=", 1)
        pairs.append((src.strip(), dst.strip()))
    return pairs


def load_config(path: Optional[str] = None) -> Config:
    path = _expand(path or os.environ.get("HEADROOM_CONFIG") or DEFAULT_CONFIG_PATH)
    if not os.path.isfile(path):
        raise ConfigError(
            "Config file not found: %s (copy config.example.ini there and edit it)" % path
        )

    parser = configparser.ConfigParser(comment_prefixes=(";", "#"))
    try:
        with open(path, encoding="utf-8") as fh:
            parser.read_file(fh)
    except (OSError, configparser.Error) as exc:
        raise ConfigError("Could not read %s: %s" % (path, exc)) from exc

    def get(section, key, fallback, conv=str):
        if not parser.has_option(section, key):
            return fallback
        # raw: a "%" in a password must not be read as interpolation.
        raw = parser.get(section, key, raw=True).strip()
        if raw == "":
            return fallback
        try:
            if conv is bool:
                return parser.getboolean(section, key, raw=True)
            return conv(raw)
        except ValueError as exc:
            raise ConfigError("[%s] %s: invalid value %r" % (section, key, raw)) from exc

    d = Config()
    cfg = Config(
        host=get("server", "host", d.host),
        port=get("server", "port", d.port, int),
        base_url=normalise_base_url(get("server", "base_url", d.base_url)),
        poll_interval=get("monitor", "poll_interval", d.poll_interval, int),
        retention_days=get("monitor", "retention_days", d.retention_days, int),
        quota_command=get("monitor", "quota_command", d.quota_command),
        filesystem=get("monitor", "filesystem", d.filesystem),
        warning=get("thresholds", "warning", d.warning, float),
        high=get("thresholds", "high", d.high, float),
        critical=get("thresholds", "critical", d.critical, float),
        scan_enabled=get("directories", "enabled", d.scan_enabled, bool),
        scan_path=_expand(get("directories", "path", d.scan_path)),
        scan_interval=get("directories", "scan_interval", d.scan_interval, int),
        scan_timeout=get("directories", "timeout", d.scan_timeout, int),
        top_n=get("directories", "top_n", d.top_n, int),
        scan_depth=get("directories", "depth", d.scan_depth, int),
        exclude=_split(get("directories", "exclude", "")),
        largest_files=get("reclaim", "largest_files", d.largest_files, int),
        duplicate_min_mb=get("reclaim", "duplicate_min_size_mb", d.duplicate_min_mb, int),
        junk_defaults=get("reclaim", "junk_defaults", d.junk_defaults, bool),
        junk=_split(get("reclaim", "junk", "")),
        tr_enabled=get("transmission", "enabled", d.tr_enabled, bool),
        tr_url=get("transmission", "url", d.tr_url),
        tr_username=get("transmission", "username", d.tr_username),
        tr_password=get("transmission", "password", d.tr_password),
        tr_download_dirs=[_expand(p) for p in
                          _split(get("transmission", "download_dirs", ""))],
        data_dir=_expand(get("storage", "data_dir", d.data_dir)),
        username=get("auth", "username", d.username),
        password_hash=get("auth", "password_hash", d.password_hash),
        rp_id=get("auth", "rp_id", d.rp_id).strip().lower(),
        origin=get("auth", "origin", d.origin).strip().rstrip("/"),
        tautulli_url=(get("tautulli", "url", "") or get("links", "tautulli_url", "")).rstrip("/"),
        tautulli_api_key=get("tautulli", "api_key", d.tautulli_api_key),
        tautulli_db_path=_expand(get("tautulli", "db_path", "")) if get("tautulli", "db_path", "") else "",
        plex_db_path=_expand(get("plex", "db_path", "")) if get("plex", "db_path", "") else "",
        plex_token=get("plex", "token", d.plex_token),
        plex_server_url=(get("plex", "server_url", d.plex_server_url) or "").rstrip("/"),
        radarr_root_folder=get("radarr", "root_folder", d.radarr_root_folder),
        radarr_quality_profile=get("radarr", "quality_profile", d.radarr_quality_profile),
        sonarr_url=(get("sonarr", "url", "") or get("links", "sonarr_url", "")).rstrip("/"),
        sonarr_api_key=get("sonarr", "api_key", d.sonarr_api_key),
        radarr_url=(get("radarr", "url", "") or get("links", "radarr_url", "")).rstrip("/"),
        radarr_api_key=get("radarr", "api_key", d.radarr_api_key),
        library_source=get("library", "source", d.library_source).lower(),
        library_cache_seconds=get("library", "cache_seconds", d.library_cache_seconds, int),
        library_sync_seconds=get("library", "sync_interval", d.library_sync_seconds, int),
        library_full_sync_seconds=get("library", "full_sync_interval", d.library_full_sync_seconds, int),
        library_refresh_seconds=get("library", "refresh_min_seconds", d.library_refresh_seconds, int),
        library_hourly_seconds=get("library", "hourly_interval", d.library_hourly_seconds, int),
        library_ui_seconds=get("library", "ui_refresh_seconds", d.library_ui_seconds, int),
        library_reconcile_at=(get("library", "full_reconcile_at", d.library_reconcile_at) or "04:00").strip(),
        library_webhook_token=get("library", "webhook_token", d.library_webhook_token),
        library_metadata_budget=get("library", "metadata_budget", d.library_metadata_budget, int),
        library_history_pages=get("library", "history_pages", d.library_history_pages, int),
        library_history_page_size=get("library", "history_page_size", d.library_history_page_size, int),
        library_history_backfill_size=get("library", "history_backfill_size", d.library_history_backfill_size, int),
        library_history_window_start=(get("library", "history_window_start", d.library_history_window_start) or "00:00").strip(),
        library_history_window_end=(get("library", "history_window_end", d.library_history_window_end) or "07:00").strip(),
        library_metadata_retry_days=get("library", "metadata_retry_days", d.library_metadata_retry_days, int),
        library_path_map=_path_map(get("library", "path_map", "")),
        library_current_season=get("library", "current_season", d.library_current_season),
        h264_min_gb=get("library", "h264_min_gb", d.h264_min_gb, float),
        h264_min_saving_gb=get("library", "h264_min_saving_gb", d.h264_min_saving_gb, float),
        h264_min_ratio=get("library", "h264_min_ratio", d.h264_min_ratio, float),
        stall_start_hours=get("replace", "stall_start_hours", d.stall_start_hours, float),
        stall_progress_hours=get("replace", "stall_progress_hours", d.stall_progress_hours, float),
        plex_url=get("links", "plex_url", d.plex_url),
        plex_server_id=get("links", "plex_server_id", d.plex_server_id),
        transmission_url=get("links", "transmission_url", d.transmission_url),
        source=path,
    )
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    import math
    for name in ("stall_start_hours", "stall_progress_hours"):
        value = getattr(cfg, name)
        if not math.isfinite(value) or value <= 0:
            raise ConfigError("[replace] %s must be greater than 0" % name)
    if not 1 <= cfg.port <= 65535:
        raise ConfigError("[server] port must be between 1 and 65535")
    if cfg.poll_interval < 60:
        raise ConfigError("[monitor] poll_interval must be at least 60 seconds")
    if cfg.retention_days < 1:
        raise ConfigError("[monitor] retention_days must be at least 1")
    if not 0 < cfg.warning < cfg.high < cfg.critical <= 100:
        raise ConfigError(
            "[thresholds] must satisfy 0 < warning < high < critical <= 100"
        )
    if cfg.scan_interval < 600:
        raise ConfigError("[directories] scan_interval must be at least 600 seconds")
    if cfg.scan_timeout < 30:
        raise ConfigError("[directories] timeout must be at least 30 seconds")
    if not 1 <= cfg.top_n <= 100:
        raise ConfigError("[directories] top_n must be between 1 and 100")
    if not 1 <= cfg.scan_depth <= 8:
        raise ConfigError("[directories] depth must be between 1 and 8")
    if not 0 <= cfg.largest_files <= 200:
        raise ConfigError("[reclaim] largest_files must be between 0 and 200")
    if cfg.duplicate_min_mb < 0:
        raise ConfigError("[reclaim] duplicate_min_size_mb must be 0 (off) or more")
    if cfg.tr_url and not cfg.tr_url.startswith(("http://", "https://")):
        raise ConfigError("[transmission] url must start with http:// or https://")
    for section, key in (("tautulli", "tautulli_url"), ("sonarr", "sonarr_url"),
                         ("radarr", "radarr_url"), ("links", "plex_url"),
                         ("plex", "plex_server_url"),
                         ("links", "transmission_url")):
        value = getattr(cfg, key)
        if value and not value.startswith(("http://", "https://")):
            raise ConfigError("[%s] url must start with http:// or https://" % section)
    if cfg.library_source not in ("auto", "live", "fixture"):
        raise ConfigError("[library] source must be auto, live or fixture")
    if cfg.library_cache_seconds < 30:
        raise ConfigError("[library] cache_seconds must be at least 30")
    if cfg.library_sync_seconds < 60:
        raise ConfigError("[library] sync_interval must be at least 60 seconds")
    if cfg.library_full_sync_seconds < cfg.library_sync_seconds:
        raise ConfigError("[library] full_sync_interval must be at least sync_interval")
    if cfg.library_refresh_seconds < 30:
        raise ConfigError("[library] refresh_min_seconds must be at least 30")
    if cfg.library_hourly_seconds < 300:
        raise ConfigError("[library] hourly_interval must be at least 300 seconds")
    if cfg.library_ui_seconds < 60:
        raise ConfigError("[library] ui_refresh_seconds must be at least 60 seconds")
    if not _clock(cfg.library_reconcile_at):
        raise ConfigError("[library] full_reconcile_at must look like 04:00")
    if cfg.library_metadata_budget < 0:
        raise ConfigError("[library] metadata_budget must be 0 or more")
    if cfg.library_history_pages < 1:
        raise ConfigError("[library] history_pages must be at least 1")
    if not 1 <= cfg.library_history_page_size <= 500:
        raise ConfigError("[library] history_page_size must be between 1 and 500")
    if not 1 <= cfg.library_history_backfill_size <= 10000:
        raise ConfigError("[library] history_backfill_size must be between 1 and 10000")
    if not _clock(cfg.library_history_window_start) or not _clock(cfg.library_history_window_end):
        raise ConfigError("[library] history window must look like 00:00")
    if cfg.library_metadata_retry_days < 1:
        raise ConfigError("[library] metadata_retry_days must be at least 1")
    if cfg.library_source == "live":
        for section, url, key in (
            ("tautulli", cfg.tautulli_url, cfg.tautulli_api_key),
            ("sonarr", cfg.sonarr_url, cfg.sonarr_api_key),
            ("radarr", cfg.radarr_url, cfg.radarr_api_key),
        ):
            if not url or not key:
                raise ConfigError("[%s] url and api_key are required when library source is live" % section)
    if bool(cfg.username) != bool(cfg.password_hash):
        raise ConfigError("[auth] set both username and password_hash, or neither")
    if cfg.password_hash and "$" not in cfg.password_hash:
        raise ConfigError("[auth] password_hash does not look like a Werkzeug password hash")
    if cfg.origin:
        from urllib.parse import urlsplit
        parts = urlsplit(cfg.origin)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            raise ConfigError("[auth] origin must be an http:// or https:// URL")
    if cfg.rp_id:
        import re
        if not re.match(r"^[a-z0-9.-]+$", cfg.rp_id) or cfg.rp_id.startswith(".") or cfg.rp_id.endswith("."):
            raise ConfigError("[auth] rp_id must be a valid domain name without scheme or port")
    if cfg.base_url and (".." in cfg.base_url or any(ch.isspace() for ch in cfg.base_url)):
        raise ConfigError("[server] base_url must not contain '..' or whitespace")
    if cfg.quota_command:
        import shlex
        try:
            tokens = shlex.split(cfg.quota_command)
        except ValueError as exc:
            raise ConfigError("[monitor] quota_command is invalid: %s" % exc) from exc
        if not tokens:
            raise ConfigError("[monitor] quota_command must not be empty")
