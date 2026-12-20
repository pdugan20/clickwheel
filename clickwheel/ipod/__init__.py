"""iPod interface — vendored from iOpenPodv2 (MIT license).

Provides read/write access to iPod iTunesDB and Play Counts files.
See LICENSE-iOpenPodv2 for the original license.
"""

from __future__ import annotations

import logging
from pathlib import Path

from clickwheel.ipod.itunesdb_parser import parse_itunesdb
from clickwheel.ipod.itunesdb_parser.playcounts import (
    PlayCountEntry,
    merge_playcounts,
    parse_playcounts,
)

logger = logging.getLogger(__name__)

# Standard iPod control paths
ITUNES_DIR = "iPod_Control/iTunes"
ITUNESDB_FILE = "iTunesDB"
ITUNESCDB_FILE = "iTunesCDB"
PLAYCOUNTS_FILE = "Play Counts"


def find_ipod(mount_path: str | Path) -> Path | None:
    """Check if an iPod is mounted at the given path.

    Returns the mount path if valid, None otherwise.
    """
    mount = Path(mount_path)
    itunes_dir = mount / ITUNES_DIR
    if itunes_dir.is_dir():
        return mount
    return None


def read_ipod(mount_path: str | Path) -> dict:
    """Read and parse the iTunesDB from a mounted iPod.

    Returns the parsed database as a nested dict/list structure.
    """
    mount = Path(mount_path)
    itunes_dir = mount / ITUNES_DIR

    # Try iTunesCDB first (compressed, newer devices), then iTunesDB
    cdb_path = itunes_dir / ITUNESCDB_FILE
    db_path = itunes_dir / ITUNESDB_FILE

    if cdb_path.exists():
        logger.info("Reading iTunesCDB from %s", cdb_path)
        return parse_itunesdb(str(cdb_path))
    elif db_path.exists():
        logger.info("Reading iTunesDB from %s", db_path)
        return parse_itunesdb(str(db_path))
    else:
        raise FileNotFoundError(f"No iTunesDB or iTunesCDB found at {itunes_dir}")


def read_play_counts(
    mount_path: str | Path,
) -> list[PlayCountEntry] | None:
    """Read play count deltas from the iPod.

    Returns list of PlayCountEntry (one per track), or None if no
    Play Counts file exists (iPod hasn't been played since last sync).
    """
    mount = Path(mount_path)
    pc_path = mount / ITUNES_DIR / PLAYCOUNTS_FILE
    return parse_playcounts(pc_path)


def get_ipod_tracks(db: dict) -> list[dict]:
    """Extract the flat track list from a parsed iTunesDB.

    Handles both the nested chunk format (mhsd > mhlt > children)
    and the flat format where mhlt is a top-level list.
    """
    # Flat format: mhlt is a top-level list of track dicts
    # Normalize capitalized keys (Title, Artist, Album) to lowercase
    mhlt = db.get("mhlt")
    if isinstance(mhlt, list):
        key_map = {
            "Title": "title",
            "Artist": "artist",
            "Album": "album",
            "Album Artist": "album_artist",
            "Genre": "genre",
            "Location": "location",
        }
        normalized = []
        for t in mhlt:
            norm = dict(t)
            for old_key, new_key in key_map.items():
                if old_key in norm:
                    norm[new_key] = norm.pop(old_key)
            normalized.append(norm)
        return normalized

    # Nested chunk format: walk children to find mhsd > mhlt
    tracks = []
    for child in db.get("children", []):
        if child.get("type") == "mhsd":
            for sub in child.get("children", []):
                if sub.get("type") == "mhlt":
                    tracks = sub.get("children", [])
                    break
            if tracks:
                break
    return tracks


def get_ipod_playlists(db: dict, *, for_write: bool = False) -> list[dict]:
    """Extract user-visible playlists from a parsed iTunesDB.

    Returns playlists from both the regular `mhlp` list AND the smart-
    playlist list (`mhlp_smart`), with the auto-generated master
    playlist filtered out (it represents the whole library, not a
    user-visible playlist under Music → Playlists on the device).

    Each dict carries: name, track_count, is_smart, item_track_ids
    (list of 32-bit MHIP trackIDs — caller can map to dbids via the
    track list if they need stable cross-write IDs).

    The writer also needs the original settings and dataset 5 browse
    categories. Keep these out of user-facing lists.
    """
    result: list[dict] = []
    for key, dataset5 in (("mhlp", False), ("mhlp_smart", True)):
        for raw in db.get(key, []) or []:
            if raw.get("isMaster") and not (dataset5 and for_write):
                continue
            items = raw.get("items") or []
            # MHOD-100 positions carry playback order. Older lists may omit
            # them. Preserve file order for incomplete lists and tied positions.
            if all(item.get("position") is not None for item in items):
                items = sorted(items, key=lambda item: item["position"])
            result.append(
                {
                    "name": raw.get("Title") or "",
                    "track_count": raw.get("trackCount") or len(items),
                    "is_smart": bool(dataset5 or raw.get("isSmartPlaylist")
                                     or "smartPlaylistData" in raw
                                     or "smartPlaylistRules" in raw),
                    "item_track_ids": [
                        item.get("trackID")
                        for item in items
                        if item.get("trackID") is not None
                    ],
                }
            )
            if for_write:
                result[-1].update(source=raw, dataset5=dataset5)
    return result


__all__ = [
    "PlayCountEntry",
    "find_ipod",
    "get_ipod_playlists",
    "get_ipod_tracks",
    "merge_playcounts",
    "read_ipod",
    "read_play_counts",
]
