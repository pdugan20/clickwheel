"""Configuration management — reads from config file, .env, and environment."""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE = ".env"
CONFIG_DIR = Path.home() / ".clickwheel"
CONFIG_FILE = CONFIG_DIR / "config.yaml"
DEFAULT_IPOD_MOUNT = "/Volumes/IPOD"
DEFAULT_IPOD_CAPACITY_GB = 64
# 24h fallback. The cheap probe in autoscan.py catches changes between
# scans, so this only kicks in to catch in-place metadata edits that
# don't bump any directory mtime.
DEFAULT_AUTO_SCAN_STALENESS_MINUTES = 1440

# Config file keys mapped to env var names
_YAML_TO_ENV = {
    "music_dir": "MUSIC_DIR",
    "library_mount_url": "CLICKWHEEL_LIBRARY_MOUNT_URL",
    "library_auto_remount": "CLICKWHEEL_LIBRARY_AUTO_REMOUNT",
    "ipod_mount": "IPOD_MOUNT",
    "ipod_capacity_gb": "IPOD_CAPACITY_GB",
    "lastfm_api_key": "LASTFM_API_KEY",
    "lastfm_api_secret": "LASTFM_API_SECRET",
    "lastfm_username": "LASTFM_USERNAME",
    "lastfm_session_key": "LASTFM_SESSION_KEY",
    "auto_scan": "AUTO_SCAN",
    "auto_scan_staleness_minutes": "AUTO_SCAN_STALENESS_MINUTES",
    "plex_enabled": "CLICKWHEEL_PLEX_ENABLED",
    "plex_url": "CLICKWHEEL_PLEX_URL",
    "plex_token": "CLICKWHEEL_PLEX_TOKEN",
    "plex_library_name": "CLICKWHEEL_PLEX_LIBRARY_NAME",
    "plex_playlist_dir": "CLICKWHEEL_PLEX_PLAYLIST_DIR",
    "plex_path_remap_local": "CLICKWHEEL_PLEX_PATH_REMAP_LOCAL",
    "plex_path_remap_plex": "CLICKWHEEL_PLEX_PATH_REMAP_PLEX",
    "apple_music_enabled": "CLICKWHEEL_APPLE_MUSIC_ENABLED",
    "apple_music_storefront": "CLICKWHEEL_APPLE_MUSIC_STOREFRONT",
    "apple_music_key_id": "APPLE_MUSIC_KEY_ID",
    "apple_music_team_id": "APPLE_MUSIC_TEAM_ID",
    "apple_music_key_file": "APPLE_MUSIC_KEY_FILE",
    "transcode_dir": "CLICKWHEEL_TRANSCODE_DIR",
    "transcode_bitrate": "CLICKWHEEL_TRANSCODE_BITRATE",
}


@dataclass
class Config:
    music_dir: Path
    project_dir: Path
    # Network-share auto-recovery: when the SMB mount backing music_dir goes
    # stale (Mac slept, NAS rebooted), clickwheel force-remounts it before a
    # file-touching op instead of hanging. library_mount_url is an explicit
    # smb://… fallback for the fully-unmounted case (the stale case recovers
    # the source from the live `mount` entry). See clickwheel/mount.py.
    library_mount_url: str = ""
    library_auto_remount: bool = True
    ipod_mount: Path = field(default_factory=lambda: Path(DEFAULT_IPOD_MOUNT))
    ipod_capacity_gb: int = DEFAULT_IPOD_CAPACITY_GB
    lastfm_api_key: str = ""
    lastfm_api_secret: str = ""
    lastfm_username: str = ""
    lastfm_session_key: str = ""
    auto_scan: bool = True
    auto_scan_staleness_minutes: int = DEFAULT_AUTO_SCAN_STALENESS_MINUTES
    plex_enabled: bool = False
    plex_url: str = ""
    plex_token: str = ""
    plex_library_name: str = "Music"
    plex_playlist_dir: str = ""
    plex_path_remap_local: str = ""
    plex_path_remap_plex: str = ""
    apple_music_enabled: bool = False
    apple_music_storefront: str = "us"
    apple_music_key_id: str = ""
    apple_music_team_id: str = ""
    apple_music_key_file: str = ""
    apple_music_developer_token: str = ""
    apple_music_user_token: str = ""
    transcode_dir: Path = None  # type: ignore[assignment]  # resolved in __post_init__
    transcode_bitrate: int = 320
    db_path: Path = field(init=False)

    @property
    def ipod_capacity_bytes(self) -> int:
        return self.ipod_capacity_gb * 1024 * 1024 * 1024

    def __post_init__(self) -> None:
        self.music_dir = Path(self.music_dir)
        self.ipod_mount = Path(self.ipod_mount)
        self.db_path = self.project_dir / "clickwheel.db"
        self.transcode_dir = (
            Path(self.transcode_dir)
            if self.transcode_dir is not None
            else self.project_dir / "transcoded"
        )
        self.transcode_bitrate = int(self.transcode_bitrate)
        # Ensure the data directory exists for installed (non-dev) users
        self.project_dir.mkdir(parents=True, exist_ok=True)


def load_config() -> Config:
    """Load config with priority: env vars > .env > ~/.clickwheel/config.yaml."""
    # Work from a fresh snapshot on every call. In particular, a long-lived
    # MCP process must see edited files without inheriting its last read.
    settings = dict(os.environ)
    data_dir = _find_data_dir()
    env_file = data_dir / ENV_FILE
    if env_file.exists():
        _load_dotenv(env_file, settings)
    _load_config_file(settings)

    music_dir = settings.get("MUSIC_DIR", "")
    if not music_dir:
        raise SystemExit(
            "[ERROR] Music folder not configured. "
            "Set music_dir in ~/.clickwheel/config.yaml"
        )

    return Config(
        music_dir=Path(music_dir),
        project_dir=data_dir,
        library_mount_url=settings.get("CLICKWHEEL_LIBRARY_MOUNT_URL", ""),
        library_auto_remount=settings.get(
            "CLICKWHEEL_LIBRARY_AUTO_REMOUNT", "true"
        ).lower()
        not in ("false", "0", "no"),
        ipod_mount=Path(settings.get("IPOD_MOUNT", DEFAULT_IPOD_MOUNT)),
        ipod_capacity_gb=int(
            settings.get("IPOD_CAPACITY_GB", DEFAULT_IPOD_CAPACITY_GB)
        ),
        lastfm_api_key=settings.get("LASTFM_API_KEY", ""),
        lastfm_api_secret=settings.get("LASTFM_API_SECRET", ""),
        lastfm_username=settings.get("LASTFM_USERNAME", ""),
        lastfm_session_key=settings.get("LASTFM_SESSION_KEY", ""),
        auto_scan=settings.get("AUTO_SCAN", "true").lower() not in ("false", "0", "no"),
        auto_scan_staleness_minutes=int(
            settings.get(
                "AUTO_SCAN_STALENESS_MINUTES",
                DEFAULT_AUTO_SCAN_STALENESS_MINUTES,
            )
        ),
        plex_enabled=settings.get("CLICKWHEEL_PLEX_ENABLED", "").lower()
        in ("1", "true", "yes"),
        plex_url=settings.get("CLICKWHEEL_PLEX_URL", ""),
        plex_token=settings.get("CLICKWHEEL_PLEX_TOKEN", ""),
        plex_library_name=settings.get("CLICKWHEEL_PLEX_LIBRARY_NAME", "Music"),
        plex_playlist_dir=settings.get("CLICKWHEEL_PLEX_PLAYLIST_DIR", ""),
        plex_path_remap_local=settings.get("CLICKWHEEL_PLEX_PATH_REMAP_LOCAL", ""),
        plex_path_remap_plex=settings.get("CLICKWHEEL_PLEX_PATH_REMAP_PLEX", ""),
        apple_music_enabled=settings.get("CLICKWHEEL_APPLE_MUSIC_ENABLED", "").lower()
        in ("1", "true", "yes"),
        apple_music_storefront=settings.get("CLICKWHEEL_APPLE_MUSIC_STOREFRONT", "us"),
        apple_music_key_id=settings.get("APPLE_MUSIC_KEY_ID", ""),
        apple_music_team_id=settings.get("APPLE_MUSIC_TEAM_ID", ""),
        apple_music_key_file=settings.get("APPLE_MUSIC_KEY_FILE", ""),
        apple_music_developer_token=settings.get("APPLE_MUSIC_DEVELOPER_TOKEN", ""),
        apple_music_user_token=settings.get("APPLE_MUSIC_USER_TOKEN", ""),
        transcode_dir=(
            Path(_transcode_dir)
            if (_transcode_dir := settings.get("CLICKWHEEL_TRANSCODE_DIR"))
            else None  # type: ignore[arg-type]  # resolved in __post_init__
        ),
        transcode_bitrate=int(settings.get("CLICKWHEEL_TRANSCODE_BITRATE", 320)),
    )


def _load_config_file(settings: dict[str, str]) -> None:
    """Fill settings that neither the environment nor .env provided."""
    if not CONFIG_FILE.exists():
        return

    try:
        data = _parse_yaml(CONFIG_FILE)
    except Exception:
        return

    for yaml_key, env_key in _YAML_TO_ENV.items():
        if yaml_key in data:
            settings.setdefault(env_key, str(data[yaml_key]))


def _parse_yaml(path: Path) -> dict:
    """Minimal YAML parser for flat key: value files. No dependency needed."""
    result = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip().strip("'\"")
            if value:
                result[key] = value
    return result


def _find_data_dir() -> Path:
    """Return the data directory for clickwheel (~/.clickwheel/)."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return CONFIG_DIR


def _load_dotenv(path: Path, settings: MutableMapping[str, str] | None = None) -> None:
    """Fill unset keys in the supplied mapping or the calling environment."""
    if settings is None:
        settings = os.environ
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'\"")
            settings.setdefault(key, value)
