"""Sync engine — copy tracks to iPod and write iTunesDB + ArtworkDB."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import stat
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

from clickwheel.ipod.itunesdb_writer import TrackInfo, write_itunesdb

if TYPE_CHECKING:
    from clickwheel.actions import IpodPlaylistSpec
    from clickwheel.ipod.itunesdb_writer.mhyp_writer import PlaylistInfo

logger = logging.getLogger(__name__)

# Leave headroom for classic firmware by limiting the entire iTunesDB
# location, including its directory, to gnupod's 49-character budget.
MAX_LOCATION_CHARS = 49
_MUSIC_PREFIX = ":iPod_Control:Music:"


def _location_key(location: str) -> str:
    """Compare iTunesDB locations using either separator and ignoring case."""
    return location.lstrip(":").replace(":", "/").lower()


def _listed_paths(
    ipod_mount: Path, ipod_db: dict | None = None, *, missing_ok: bool = False
) -> set[str] | None:
    """Reserve even missing files named by the database. None disables reuse."""
    from clickwheel.ipod import get_ipod_tracks, read_ipod

    try:
        if ipod_db is None:
            ipod_db = read_ipod(ipod_mount)
        tracks = get_ipod_tracks(ipod_db)
        if not tracks and not isinstance(ipod_db.get("mhlt"), list):
            return None
        return {_location_key(t.get("location") or "") for t in tracks}
    except FileNotFoundError:
        return set() if missing_ok else None
    except Exception:
        logger.warning("Could not read the iTunesDB", exc_info=True)
        return None


def _matches_copy(src: Path, dest: Path) -> bool:
    """An unlisted file may still belong to another pending database write."""
    info = dest.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != src.stat().st_size:
        return False
    with src.open("rb") as original, dest.open("rb") as existing:
        while block := original.read(1024 * 1024):
            if existing.read(len(block)) != block:
                return False
        return not existing.read(1)


def _reserve_track_path(
    folder: Path, src: Path, taken: set[str], *, allow_reuse: bool
) -> tuple[Path, bool]:
    """Return a short destination and whether this transfer created it."""
    stem = re.sub(r"[^A-Za-z0-9]+", "_", src.stem).strip("_")
    room = MAX_LOCATION_CHARS - len(f"{_MUSIC_PREFIX}{folder.name}/") - len(src.suffix)
    for n in count():
        tag = f"{n:x}_"
        keep = room - len(tag)
        if keep < 0:
            raise OSError("No short iPod filename available")
        tail = stem[-keep:].lstrip("_") if keep else ""
        dest = folder / (tag + tail + src.suffix)
        key = _location_key(f"{_MUSIC_PREFIX}{folder.name}/{dest.name}")
        if key in taken:
            continue
        try:
            dest.touch(exist_ok=False)
        except FileExistsError:
            if not allow_reuse or not _matches_copy(src, dest):
                continue
            created = False
        else:
            created = True
        taken.add(key)
        return dest, created


def track_to_trackinfo(track: dict, ipod_filename: str) -> TrackInfo:
    """Convert a clickwheel DB track dict to an iTunesDB TrackInfo."""
    fmt = (track.get("format") or "mp3").lower()
    # iPod paths use colon separators
    ipod_path = f"{_MUSIC_PREFIX}{ipod_filename}"

    return TrackInfo(
        title=track.get("title") or "Unknown",
        location=ipod_path,
        size=track.get("file_size") or 0,
        length=int((track.get("duration_seconds") or 0) * 1000),
        filetype=fmt,
        bitrate=track.get("bitrate") or 0,
        sample_rate=track.get("sample_rate") or 44100,
        artist=track.get("artist"),
        album=track.get("album"),
        album_artist=track.get("album_artist"),
        genre=track.get("genre"),
        year=track.get("year") or 0,
        track_number=track.get("track_number") or 0,
        disc_number=track.get("disc_number") or 1,
    )


def copy_tracks_to_ipod(
    tracks: list[dict],
    ipod_mount: Path,
    progress_callback=None,
    *,
    ipod_db: dict | None = None,
    created_paths: list[str] | None = None,
) -> tuple[list[tuple[dict, str]], list[dict]]:
    """Copy track files to iPod Music directory.

    Returns ``(copied, failed)`` where ``copied`` is a list of
    (track_dict, ipod_relative_path) tuples for tracks that were
    successfully copied, and ``failed`` is the list of track dicts that
    could not be copied.

    A byte-identical unlisted file can satisfy a retry without being rewritten.
    Only newly created locations go into created_paths for cancellation cleanup.
    """
    music_dir = ipod_mount / "iPod_Control" / "Music"
    music_dir.mkdir(parents=True, exist_ok=True)
    for i in range(50):
        (music_dir / f"F{i:02d}").mkdir(exist_ok=True)

    copied: list[tuple[dict, str]] = []
    failed: list[dict] = []
    listed = _listed_paths(ipod_mount, ipod_db, missing_ok=True)
    taken = listed if listed is not None else set()

    for i, track in enumerate(tracks):
        src = Path(track["path"])
        subdir = f"F{i % 50:02d}"
        created = False
        try:
            dest, created = _reserve_track_path(
                music_dir / subdir, src, taken, allow_reuse=listed is not None
            )
            rel = f"{subdir}/{dest.name}"
            if created:
                shutil.copy(str(src), str(dest))
                if created_paths is not None:
                    created_paths.append(_MUSIC_PREFIX + rel)
            copied.append((track, rel))
            ok = True
        except OSError:
            if created:
                with contextlib.suppress(OSError):
                    dest.unlink()
            failed.append(track)
            ok = False

        if progress_callback and progress_callback(i + 1, len(tracks), ok) is False:
            break

    return copied, failed


def discard_uncommitted_copies(ipod_mount: Path, created_paths: list[str]) -> None:
    """Keep anything another transfer has claimed since we started copying."""
    if not created_paths:
        return
    listed = _listed_paths(ipod_mount)
    if listed is None:
        return  # Without a current database we cannot prove these are unused.
    unlink_ipod_track_files(
        ipod_mount, [loc for loc in created_paths if _location_key(loc) not in listed]
    )


def unlink_ipod_track_files(
    ipod_mount: Path,
    locations: list[str],
) -> int:
    """Delete the physical track files for the given iTunesDB locations.

    iTunesDB locations are colon-prefixed paths like
    `:iPod_Control:Music:F00/foo.mp3`. We rewrite to filesystem paths
    relative to `ipod_mount` and unlink. Failures are logged but don't
    raise — partial cleanup is preferable to refusing the operation
    entirely. The iTunesDB has already been rewritten by the caller, so
    even if a file remains on disk it's no longer reachable through the
    iPod UI; it just wastes space.

    Returns the count of files successfully removed.
    """
    removed = 0
    for loc in locations:
        if not loc:
            continue
        # ":iPod_Control:Music:F00/foo.mp3" → "iPod_Control/Music/F00/foo.mp3"
        rel = loc.lstrip(":").replace(":", "/")
        target = ipod_mount / rel
        try:
            target.unlink()
            removed += 1
        except FileNotFoundError:
            # Nothing was unlinked, so don't report the size as reclaimed.
            continue
        except OSError:
            logger.warning("Could not unlink %s", target, exc_info=True)
    return removed


def _existing_track_to_trackinfo(t: dict) -> TrackInfo:
    """Convert an existing iTunesDB track dict (read via
    `clickwheel.ipod.get_ipod_tracks`) back to a `TrackInfo` for re-writing.

    Preserves play counts, dates, ratings, dbid, etc. so re-writing the
    iTunesDB doesn't lose user-meaningful state. Without this round-trip
    helper, a sync would clobber every previously-written track.
    """
    played_mark = t.get("playedMark")
    return TrackInfo(
        title=t.get("title") or "Unknown",
        location=t.get("location") or "",
        size=t.get("size") or 0,
        length=t.get("length") or 0,
        filetype=t.get("filetype") or "mp3",
        bitrate=t.get("bitrate") or 0,
        sample_rate=t.get("sampleRate") or 44100,
        vbr=bool(t.get("vbr")),
        artist=t.get("artist"),
        album=t.get("album"),
        album_artist=t.get("album_artist"),
        genre=t.get("genre"),
        year=t.get("year") or 0,
        track_number=t.get("trackNumber") or 0,
        total_tracks=t.get("totalTracks") or 0,
        disc_number=t.get("discNumber") or 1,
        total_discs=t.get("totalDiscs") or 1,
        bpm=t.get("bpm") or 0,
        compilation=bool(t.get("compilation")),
        rating=t.get("rating") or 0,
        play_count=t.get("playCount") or 0,
        skip_count=t.get("skipCount") or 0,
        volume=t.get("volume") or 0,
        start_time=t.get("startTime") or 0,
        stop_time=t.get("stopTime") or 0,
        sound_check=t.get("soundCheck") or 0,
        bookmark_time=t.get("bookmarkTime") or 0,
        checked=t.get("checked") or 0,
        gapless_data=t.get("gaplessData") or 0,
        gapless_track_flag=t.get("gaplessTrackFlag") or 0,
        gapless_album_flag=t.get("gaplessAlbumFlag") or 0,
        pregap=t.get("pregap") or 0,
        postgap=t.get("postgap") or 0,
        sample_count=t.get("sampleCount") or 0,
        encoder_flag=t.get("encoderFlag") or 0,
        skip_when_shuffling=bool(t.get("skipWhenShuffling")),
        remember_position=bool(t.get("rememberPosition")),
        podcast_flag=t.get("podcastFlag") or 0,
        movie_file_flag=t.get("movieFileFlag") or 0,
        played_mark=played_mark if played_mark is not None else -1,
        explicit_flag=t.get("explicitFlag") or 0,
        date_added=t.get("dateAdded") or 0,
        date_released=t.get("dateReleased") or 0,
        last_modified=t.get("lastModified") or 0,
        last_played=t.get("lastPlayed") or 0,
        last_skipped=t.get("lastSkipped") or 0,
        track_id=t.get("trackID") or 0,
        dbid=t.get("dbid") or 0,
        # Artwork link — needed so write_artworkdb's preserve-existing
        # path recognizes this track and copies the existing image into
        # the rewritten ArtworkDB. Without these, merged tracks lose
        # their album art the next time we sync new tracks.
        mhii_link=t.get("mhiiLink") or 0,
        artwork_count=t.get("artworkCount") or 0,
        artwork_size=t.get("artworkSize") or 0,
    )


def _existing_playlist_info(raw: dict, dbids: list[int]) -> "PlaylistInfo":
    """Restore playlist identity, settings and rules from the parsed database."""
    from base64 import b64decode

    from clickwheel.ipod.itunesdb_writer.mhyp_writer import PlaylistInfo
    from clickwheel.ipod.itunesdb_writer.mhod_spl_writer import (
        prefs_from_parsed,
        rules_from_parsed,
    )

    source = raw["source"]

    def blob(key: str) -> bytes | None:
        # mhbd_parser encodes byte fields for JSON after parsing the chunks.
        value = source.get(key)
        return b64decode(value, validate=True) if isinstance(value, str) else value

    info = PlaylistInfo(
        name=raw["name"],
        track_ids=dbids,
        playlist_id=source.get("playlistID"),
        master=bool(source.get("isMaster")),
        sortorder=source.get("sortOrder", 0),
        podcast_flag=source.get("podcastFlag", 0),
        group_flag=source.get("groupFlag", 0),
        mhsd5_type=source.get("mhsd5Type", 0),
        raw_mhod100=blob("rawMhod100"),
        raw_mhod102=blob("rawMhod102"),
    )
    if raw["is_smart"]:
        prefs = source["smartPlaylistData"]
        rules = source["smartPlaylistRules"]
        if (
            not isinstance(prefs, dict)
            or "liveUpdate" not in prefs
            or not isinstance(rules, dict)
            or "error" in rules
            or not isinstance(rules.get("rules"), list)
            or rules.get("ruleCount") != len(rules["rules"])
            or any(
                not isinstance(r, dict) or "warning" in r
                or "fieldID" not in r or "actionID" not in r
                for r in rules["rules"]
            )
        ):
            raise ValueError("Incomplete smart playlist rules")
        info.smart_prefs = prefs_from_parsed(prefs)
        info.smart_rules = rules_from_parsed(rules)
    return info


def write_ipod_db(
    ipod_mount: Path,
    copied_tracks: list[tuple[dict, str]],
    *,
    full_replace: bool = False,
    artwork_sources: list[dict] | None = None,
    playlist_specs: "list[IpodPlaylistSpec] | None" = None,
    overwrite_playlist_names: set[str] | None = None,
    remove_track_locations: set[str] | None = None,
    remove_playlist_names: set[str] | None = None,
) -> bool:
    """Write the iTunesDB. By default MERGES with the existing iTunesDB on
    the iPod, preserving previously-synced tracks (and their play counts /
    dates / dbid / etc.). This is the only safe default — sync is supposed
    to be additive, and the underlying `write_itunesdb` is "replace
    everything" semantics, so without merging we orphan every previous
    track on the device.

    Args:
        ipod_mount: iPod mount point.
        copied_tracks: list of (clickwheel_track_dict, ipod_relative_path)
                       tuples for tracks just copied to the iPod.
        artwork_sources: local records for a cover-only update. No playlist
                         needs to be created or overwritten.
        full_replace: if True, write ONLY `copied_tracks` and clobber
                      existing tracks. Use only for deliberate
                      wipe-and-fill operations. **DEFAULT FALSE** — every
                      common caller wants merge semantics.
        playlist_specs: optional list of IpodPlaylistSpec entries to
                        write as user-visible playlists under
                        Music → Playlists on the device. Each spec's
                        tracks are matched to TrackInfo dbids via the
                        merged track list and emitted as a PlaylistInfo
                        with the right references.
        overwrite_playlist_names: names of existing iPod-side playlists
                        that should NOT be preserved during merge. Used
                        when the caller is replacing/renaming a same-
                        name playlist. Defaults to the names in
                        `playlist_specs` (replace-on-write semantics).
        remove_track_locations: iTunesDB `location` strings (with colon
                        prefix) for tracks to drop from the rewritten
                        iTunesDB. Used by `remove_tracks_from_ipod`.
                        The caller is responsible for unlinking the
                        physical files separately — this function only
                        rewrites the database.
        remove_playlist_names: names of iPod-side playlists to drop
                        from the rewritten iTunesDB. Used by
                        `remove_ipod_playlist`. Tracks referenced by
                        the removed playlist are NOT deleted from the
                        library — only the playlist artifact goes away.

    An unreadable database or an unrepresentable playlist aborts the merge.
    A retry can reuse the copied files and the original playlist specifications.
    """
    from clickwheel.ipod import get_ipod_playlists, get_ipod_tracks, read_ipod
    from clickwheel.ipod.itunesdb_writer.mhit_writer import generate_dbid
    from clickwheel.ipod.itunesdb_writer.mhyp_writer import PlaylistInfo

    from clickwheel.actions import AmbiguousTrackError, _Recordings

    new_track_infos: list[TrackInfo] = []
    pc_file_paths: dict[int, str] = {}
    new_locations: set[str] = set()
    new_path_to_dbid: dict[str, int] = {}

    for track, ipod_rel in copied_tracks:
        ti = track_to_trackinfo(track, ipod_rel)
        if ti.dbid == 0:
            # Pre-assign so playlist_specs can reference newly-copied
            # tracks. write_itunesdb would otherwise lazy-assign during
            # write — too late for our matching pass below.
            ti.dbid = generate_dbid()
        new_track_infos.append(ti)
        new_locations.add(_location_key(ti.location))
        if track.get("path"):
            # Keyed by dbid: write_itunesdb's artwork step matches tracks
            # to source files by dbid. track_id is still 0 here, so keying
            # by it put every new track on key 0, which the artwork step
            # drops, and no artwork was ever generated.
            pc_file_paths[ti.dbid] = track["path"]
            new_path_to_dbid[track["path"]] = ti.dbid

    track_infos: list[TrackInfo] = list(new_track_infos)
    retained: list[dict] = []
    removed_ids: set[int] = set()
    removed_locations: set[str] = set()
    existing_playlists: list[dict] = []

    remove_locs = remove_track_locations or set()

    track_id_to_dbid: dict[int, int] = {}
    if not full_replace:
        try:
            ipod_db = read_ipod(ipod_mount)
            existing_tracks = get_ipod_tracks(ipod_db)
            if not isinstance(ipod_db.get("mhlt"), list) and not existing_tracks:
                logger.error("Missing track list in iTunesDB")
                return False
            existing_playlists = get_ipod_playlists(ipod_db, for_write=True)
            for t in existing_tracks:
                loc = t.get("location") or ""
                if _location_key(loc) in new_locations:
                    # A delayed retry must not evict a track added since the copy.
                    logger.error("An iPod track already owns the copied location")
                    return False
                if loc in remove_locs:
                    removed_locations.add(loc)
                    if t.get("trackID") is not None:
                        removed_ids.add(t["trackID"])
                    continue
                ti = _existing_track_to_trackinfo(t)
                if not ti.dbid:
                    ti.dbid = generate_dbid()
                track_infos.append(ti)
                retained.append({**t, "dbid": ti.dbid})
                tid = t.get("trackID")
                if tid is not None:
                    track_id_to_dbid[tid] = ti.dbid
        except Exception:
            logger.exception("Cannot safely read the existing iTunesDB for merge")
            return False

    # Only an explicit removal of the final indexed track can empty a library.
    if removed_locations != remove_locs or (not track_infos and not removed_locations):
        logger.warning("The device library no longer matches the requested changes")
        return False

    existing = _Recordings(retained)

    def resolve(track: dict) -> int | None:
        path = track.get("path")
        if path and path in new_path_to_dbid:
            return new_path_to_dbid[path]
        found = existing.match(track)
        if not found:
            return None
        dbid = found["dbid"]
        if (path and not track.get("missing_since") and not found.get("mhiiLink")
                and not found.get("artworkBySongID")):
            pc_file_paths[dbid] = path
        return dbid

    new_playlist_infos: list[PlaylistInfo] = []
    try:
        for track in artwork_sources or []:
            resolve(track)
        if artwork_sources and not pc_file_paths:
            return False
        for spec in playlist_specs or []:
            ids: list[int] = []
            for record in spec.tracks:
                dbid = resolve(record)
                if not dbid:
                    logger.error("Could not resolve a track in playlist %r", spec.name)
                    return False
                ids.append(dbid)
            new_playlist_infos.append(PlaylistInfo(name=spec.name, track_ids=ids))
    except AmbiguousTrackError:
        logger.exception("Cannot map recordings to unique iPod tracks")
        return False

    # Preserve existing playlists and abort when we cannot round-trip one.
    new_names = (
        overwrite_playlist_names
        if overwrite_playlist_names is not None
        else {spec.name for spec in (playlist_specs or [])}
    )
    drop_names = remove_playlist_names or set()
    preserved_playlist_infos: list[PlaylistInfo] = []
    categories: list[PlaylistInfo] = []
    for raw in existing_playlists:
        name = raw.get("name") or ""
        source = raw["source"]
        master = bool(source.get("isMaster"))
        if not master and name in drop_names:
            continue
        if not master and name in new_names:
            if raw["is_smart"]:
                logger.error("Cannot overwrite smart playlist %r", name)
                return False
            continue
        dbids = []
        if raw.get("track_count") != len(raw.get("item_track_ids", [])):
            logger.error("Incomplete playlist %r", name)
            return False
        for tid in raw.get("item_track_ids", []):
            if tid in removed_ids:
                continue
            dbid = track_id_to_dbid.get(tid)
            if not dbid:
                logger.error("Could not preserve a track in playlist %r", name)
                return False
            dbids.append(dbid)
        try:
            info = _existing_playlist_info(raw, dbids)
        except (TypeError, ValueError, KeyError):
            logger.exception("Cannot safely preserve playlist %r", name)
            return False
        if raw["dataset5"]:
            categories.append(info)
        else:
            preserved_playlist_infos.append(info)

    all_playlists = new_playlist_infos + preserved_playlist_infos

    try:
        return write_itunesdb(
            ipod_path=str(ipod_mount),
            tracks=track_infos,
            pc_file_paths=pc_file_paths if pc_file_paths else None,
            playlists=all_playlists if all_playlists else None,
            smart_playlists=categories or None,
            require_artwork=bool(artwork_sources),
        )
    except Exception:
        logger.exception("Failed to write iTunesDB")
        return False
