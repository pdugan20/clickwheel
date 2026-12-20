"""SQLite database for library index and selections."""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

# Use the same display group for artist counts, selection, and removal.
ARTIST_NAME = """COALESCE(NULLIF(CASE WHEN album_artist = album THEN artist
                     ELSE COALESCE(NULLIF(album_artist, ''), artist) END,
                     ''), 'Unknown')"""


def fold_text(value: str | None) -> str:
    return unicodedata.normalize("NFC", (value or "").strip().casefold())


def _playlist_track(row: sqlite3.Row) -> dict:
    track = dict(row)
    # SQLite CURRENT_TIMESTAMP is a UTC string, including in older indexes.
    missing = track["missing_since"]
    if isinstance(missing, str):
        stamp = datetime.fromisoformat(missing)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        track["missing_since"] = stamp.timestamp()
    return track


class UnknownPlaylistPathsError(ValueError):
    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        super().__init__("Unknown playlist tracks", paths)


SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    title TEXT,
    artist TEXT,
    album TEXT,
    album_artist TEXT,
    genre TEXT,
    track_number INTEGER,
    disc_number INTEGER,
    year INTEGER,
    duration_seconds REAL,
    bitrate INTEGER,
    sample_rate INTEGER,
    format TEXT,
    file_size INTEGER,
    has_art INTEGER DEFAULT 0,
    art_width INTEGER,
    art_height INTEGER,
    scanned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    mtime REAL,
    missing_since TIMESTAMP
);

CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    description TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    position INTEGER,
    PRIMARY KEY (playlist_id, track_id),
    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE,
    FOREIGN KEY (track_id) REFERENCES tracks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS scrobble_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artist TEXT NOT NULL,
    album TEXT,
    title TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    duration_seconds REAL,
    submitted INTEGER DEFAULT 0,
    submitted_at TIMESTAMP,
    submission_started_at TIMESTAMP,
    UNIQUE(artist, title, timestamp)
);

CREATE TABLE IF NOT EXISTS scan_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS apple_music_song_map (
    track_path TEXT PRIMARY KEY,
    song_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    confidence REAL NOT NULL,
    storefront TEXT NOT NULL,
    matched_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- MusicBrainz lookup cache. status='matched' rows have a real mbid +
-- year; status='unmatched' rows record albums MB couldn't resolve, so
-- subsequent fix runs don't burn the 1-req/s rate limit on known
-- no-matches. Invalidated wholesale by `clickwheel fix --refresh-mb`.
CREATE TABLE IF NOT EXISTS mb_matches (
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    status TEXT NOT NULL,
    mbid TEXT,
    year INTEGER,
    fetched_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (artist, album)
);

-- Last.fm genre lookup cache. Same shape as mb_matches: positive +
-- negative outcomes are both cached so subsequent fix runs skip the
-- network entirely. Invalidated by `clickwheel fix --refresh-genres`.
CREATE TABLE IF NOT EXISTS genre_matches (
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    status TEXT NOT NULL,
    genre TEXT,
    fetched_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (artist, album)
);

-- Album folders the `fix` Plex fallback has already looked up, with a
-- digest of the tracks after tagging and whether Plex supplied what
-- was missing. Keyed by folder because fix works one folder at a time (a
-- two-disc album can span two folders). Later fix runs skip a folder's Plex
-- lookup while its files are unchanged, so an unchanged library makes no
-- Plex calls. Folders with a Plex error or a failed file write aren't
-- recorded, so they're retried. Cleared by `clickwheel fix --refresh-mb`.
-- CREATE IF NOT EXISTS covers existing DBs, so no _migrate() entry is needed.
CREATE TABLE IF NOT EXISTS plex_art_lookups (
    folder TEXT PRIMARY KEY,
    tracks_digest TEXT NOT NULL,
    found INTEGER NOT NULL,
    fetched_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- FLAC→MP3 transcode cache. Maps a source FLAC path (+ its mtime at
-- conversion time) to the MP3 written under cfg.transcode_dir. Keep the
-- encoder's stat data independent of scans so replacing a file at the same
-- path does not give the converter ownership of the replacement.
CREATE TABLE IF NOT EXISTS transcodes (
    source_path  TEXT PRIMARY KEY,
    source_mtime REAL NOT NULL,
    output_path  TEXT NOT NULL,
    output_mtime_ns INTEGER,
    output_size INTEGER,
    bitrate      INTEGER NOT NULL,
    converted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album);
CREATE INDEX IF NOT EXISTS idx_tracks_album_artist ON tracks(album_artist);
CREATE INDEX IF NOT EXISTS idx_tracks_genre ON tracks(genre);
CREATE INDEX IF NOT EXISTS idx_tracks_format ON tracks(format);
CREATE INDEX IF NOT EXISTS idx_playlist_position
    ON playlist_tracks(playlist_id, position);
CREATE INDEX IF NOT EXISTS idx_am_song_map_kind ON apple_music_song_map(kind);
CREATE INDEX IF NOT EXISTS idx_am_reverse
    ON apple_music_song_map(song_id, storefront, confidence DESC, matched_at DESC);

-- Match results belong to this recording, not just to its filename.
CREATE TRIGGER IF NOT EXISTS clear_changed_song
AFTER UPDATE OF artist, title, album, disc_number, track_number ON tracks
WHEN OLD.artist IS NOT NEW.artist OR OLD.title IS NOT NEW.title
  OR OLD.album IS NOT NEW.album OR OLD.disc_number IS NOT NEW.disc_number
  OR OLD.track_number IS NOT NEW.track_number
BEGIN
    DELETE FROM apple_music_song_map WHERE track_path = OLD.path;
END;
CREATE TRIGGER IF NOT EXISTS clear_removed_song AFTER DELETE ON tracks
BEGIN
    DELETE FROM apple_music_song_map WHERE track_path = OLD.path;
END;
"""


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("fold_text", 1, fold_text, deterministic=True)
        self._editing_playlist = False
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        try:
            self._init_schema()
        except BaseException:
            self.conn.close()
            raise

    def _init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        if self.conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            # The CLI and MCP server can open the same pre-upgrade index.
            # Serialize the schema checks with the ALTERs, then recheck the
            # version in case another process migrated it while we waited.
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if self.conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                    self._migrate()
                    self.conn.execute("PRAGMA user_version = 1")

    def _migrate(self) -> None:
        """Run schema migrations for columns added after initial release."""
        cur = self.conn.execute("PRAGMA table_info(tracks)")
        columns = {row["name"] for row in cur.fetchall()}
        if "mtime" not in columns:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN mtime REAL")
        if "missing_since" not in columns:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN missing_since TIMESTAMP")

        pl_columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(playlists)").fetchall()
        }
        if "description" not in pl_columns:
            self.conn.execute("ALTER TABLE playlists ADD COLUMN description TEXT")

        if "submission_started_at" not in {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(scrobble_cache)")
        }:
            self.conn.execute(
                "ALTER TABLE scrobble_cache ADD COLUMN submission_started_at TIMESTAMP"
            )

        transcode_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(transcodes)")
        }
        for field in ("output_mtime_ns", "output_size"):
            if field not in transcode_columns:
                self.conn.execute(f"ALTER TABLE transcodes ADD COLUMN {field} INTEGER")

        # Older releases left gaps when tracks were removed. Normalize once
        # so position is a zero-based page cursor, without editing timestamps.
        for row in self.conn.execute("SELECT id FROM playlists").fetchall():
            self._compact_positions(row["id"])

    def _compact_positions(self, playlist_id: int) -> None:
        rows = self.conn.execute(
            "SELECT rowid, position FROM playlist_tracks WHERE playlist_id = ? "
            "ORDER BY position, rowid",
            (playlist_id,),
        ).fetchall()
        self.conn.executemany(
            "UPDATE playlist_tracks SET position = ? WHERE rowid = ?",
            ((n, row["rowid"]) for n, row in enumerate(rows) if row["position"] != n),
        )

    def upsert_track(self, track: dict) -> None:
        """Insert or update a track record."""
        track = {"missing_since": None, **track}
        columns = list(track.keys())
        placeholders = ", ".join(f":{c}" for c in columns)
        updates = ", ".join(f"{c} = :{c}" for c in columns if c != "path")
        sql = f"""
            INSERT INTO tracks ({", ".join(columns)})
            VALUES ({placeholders})
            ON CONFLICT(path) DO UPDATE SET {updates}, scanned_at = CURRENT_TIMESTAMP
        """
        self.conn.execute(sql, track)

    def commit(self) -> None:
        self.conn.commit()

    def clear_tracks(self) -> None:
        """Remove all tracks from the index."""
        self.conn.execute("DELETE FROM tracks")
        self.conn.commit()

    def record_transcode(
        self,
        source_path: str,
        source_mtime: float,
        output_path: str,
        bitrate: int,
        *,
        output_mtime_ns: int | None = None,
        output_size: int | None = None,
        commit: bool = True,
    ) -> None:
        """Upsert a conversion, optionally within the publication transaction."""
        self.conn.execute(
            """
            INSERT INTO transcodes (
                source_path, source_mtime, output_path, bitrate,
                output_mtime_ns, output_size
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                source_mtime = excluded.source_mtime,
                output_path = excluded.output_path,
                bitrate = excluded.bitrate,
                output_mtime_ns = excluded.output_mtime_ns,
                output_size = excluded.output_size,
                converted_at = CURRENT_TIMESTAMP
            """,
            (
                source_path,
                source_mtime,
                output_path,
                bitrate,
                output_mtime_ns,
                output_size,
            ),
        )
        if commit:
            self.conn.commit()

    def get_transcode(self, source_path: str) -> dict | None:
        """Return the transcode record for a source FLAC path, or None."""
        row = self.conn.execute(
            "SELECT * FROM transcodes WHERE source_path = ?", (source_path,)
        ).fetchone()
        return dict(row) if row else None

    def list_transcodes(self) -> list[dict]:
        """Return all transcode records, newest first."""
        rows = self.conn.execute(
            "SELECT * FROM transcodes ORDER BY converted_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------------
    # Library queries
    #
    # Contract: queries that build NEW state (artist/album/track listings,
    # stats, "what's available to add to a playlist") filter
    # `missing_since IS NULL` — they reflect playable music. Queries that
    # report EXISTING playlist state (`get_playlist`, `list_playlists`,
    # `get_playlist_artists`, `get_playlist_size`) preserve dead refs so
    # users can see them and run `heal_playlist`.
    # ---------------------------------------------------------------------

    def get_stats(self) -> dict:
        """Return summary statistics about the playable library.

        Excludes tracks flagged missing on disk (set by the last scan).
        For total-with-missing counts and missing-track stats, see
        `actions.library_health`.
        """
        row = self.conn.execute("""
            SELECT
                COUNT(*) as total_tracks,
                COUNT(DISTINCT artist) as artists,
                COUNT(DISTINCT album) as albums,
                SUM(file_size) as total_bytes,
                SUM(duration_seconds) as total_seconds,
                SUM(CASE WHEN has_art = 1 THEN 1 ELSE 0 END) as with_art,
                SUM(CASE WHEN has_art = 0 THEN 1 ELSE 0 END) as without_art,
                SUM(CASE WHEN genre IS NULL OR genre = ''
                    THEN 1 ELSE 0 END) as missing_genre,
                SUM(CASE WHEN title IS NULL OR title = ''
                    THEN 1 ELSE 0 END) as missing_title,
                SUM(CASE WHEN artist IS NULL OR artist = ''
                    THEN 1 ELSE 0 END) as missing_artist
            FROM tracks
            WHERE missing_since IS NULL
        """).fetchone()
        return {key: value or 0 for key, value in dict(row).items()}

    def get_format_breakdown(self) -> list[dict]:
        """Return track counts grouped by format. Playable tracks only."""
        rows = self.conn.execute("""
            SELECT format, COUNT(*) as count, SUM(file_size) as total_bytes
            FROM tracks
            WHERE missing_since IS NULL
            GROUP BY format
            ORDER BY count DESC
        """).fetchall()
        return [dict(r) for r in rows]

    def get_artists(self) -> list[dict]:
        """Return all artists with track/album counts and total size.
        Playable tracks only — artists with all-missing tracks disappear.

        When `album_artist == album`, the file is treated as having a
        corrupt albumartist tag (a legacy Zune/WMP pattern where the
        album title got written into the albumartist slot) and the
        per-track `artist` is used for the display name instead.
        """
        rows = self.conn.execute(f"""
            SELECT
                {ARTIST_NAME} AS name,
                COUNT(*) as tracks,
                COUNT(DISTINCT album) + MAX(album IS NULL) as albums,
                SUM(file_size) as total_bytes
            FROM tracks
            WHERE format != 'flac' AND missing_since IS NULL
            GROUP BY name
            ORDER BY name COLLATE NOCASE
        """).fetchall()
        return [dict(r) for r in rows]

    def tracks_under(self, target: Path) -> dict[Path, dict]:
        """Indexed source tracks below a directory, excluding converted siblings."""
        prefix = str(target).rstrip("/") + "/"
        rows = self.conn.execute(
            "SELECT path, artist, album_artist, album, title, year, mtime, file_size "
            "FROM tracks WHERE missing_since IS NULL AND instr(path, ?) = 1 "
            "ORDER BY path",
            (prefix,),
        )
        return {Path(row["path"]): dict(row) for row in rows}

    def find_corrupt_albumartists(self, path_prefix: str) -> list[dict]:
        """Return tracks whose `album_artist` wrongly equals the album title.

        The legacy Zune/WMP corruption pattern: `album_artist == album` with
        a distinct per-track `artist`. Scoped by `path_prefix` so a
        `clickwheel fix <subdir>` invocation can target one folder.

        Used by `actions.repair_albumartist` to skip a full filesystem
        walk — only the known-broken files get opened over SMB.
        """
        # `_` and `%` are LIKE wildcards. Music paths legitimately contain
        # underscores (`Foo_Bar`), so we escape them — otherwise the
        # prefix match would silently include unrelated trees.
        escaped = (
            path_prefix.rstrip("/")
            .replace("\\", "\\\\")
            .replace("_", "\\_")
            .replace("%", "\\%")
        )
        pattern = escaped + "/%"
        rows = self.conn.execute(
            """
            SELECT path, artist, album_artist, album
            FROM tracks
            WHERE album_artist IS NOT NULL
              AND album IS NOT NULL
              AND artist IS NOT NULL
              AND album_artist = album
              AND album_artist != artist
              AND NOT EXISTS (
                  SELECT 1 FROM tracks AS peer
                  WHERE peer.album = tracks.album AND peer.artist = tracks.album_artist
                    AND peer.album_artist = tracks.album_artist
                    AND peer.missing_since IS NULL
              )
              AND missing_since IS NULL
              AND path LIKE ? ESCAPE '\\'
            ORDER BY path
            """,
            (pattern,),
        ).fetchall()
        return [dict(r) for r in rows]

    def path_batches(self, paths: list[str]) -> Iterator[list[str]]:
        """Deduplicate before batching to preserve SQL IN semantics."""
        limit = min(1000, self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
        unique = list(dict.fromkeys(paths))
        for i in range(0, len(unique), limit):
            yield unique[i : i + limit]

    def album_metadata_complete(self, paths: list[str]) -> bool:
        """True if every indexed track in `paths` already has art AND a
        year set. Used by the artwork pass to skip MB lookups for
        albums that are already fully populated.

        Returns False if any path is missing from the index — that
        means the album hasn't been scanned yet, so we can't claim
        completeness.
        """
        for batch in self.path_batches(paths):
            placeholders = ",".join("?" * len(batch))
            count = self.conn.execute(
                f"SELECT COUNT(*) FROM tracks WHERE path IN ({placeholders}) "
                "AND missing_since IS NULL AND has_art = 1 "
                "AND year IS NOT NULL AND year != 0",
                batch,
            ).fetchone()[0]
            if count != len(batch):
                return False
        return True

    def get_mb_match(self, artist: str, album: str) -> dict | None:
        """Return the cached MusicBrainz match for (artist, album), or
        None if nothing's cached. A cached row with status='unmatched'
        is returned too — callers should treat that as a definitive
        no-match (don't re-query MB) until the cache is refreshed.
        """
        row = self.conn.execute(
            """
            SELECT status, mbid, year, fetched_at
            FROM mb_matches
            WHERE artist = ? AND album = ?
            """,
            (artist, album),
        ).fetchone()
        return dict(row) if row else None

    def save_mb_match(
        self,
        artist: str,
        album: str,
        *,
        mbid: str | None,
        year: int | None,
    ) -> None:
        """Cache a MusicBrainz lookup result. Pass `mbid=None` to
        record a definitive no-match (status='unmatched')."""
        status = "matched" if mbid else "unmatched"
        self.conn.execute(
            """
            INSERT INTO mb_matches (artist, album, status, mbid, year)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(artist, album) DO UPDATE SET
                status = excluded.status,
                mbid = excluded.mbid,
                year = excluded.year,
                fetched_at = CURRENT_TIMESTAMP
            """,
            (artist, album, status, mbid, year),
        )
        self.conn.commit()

    def clear_mb_cache(self) -> int:
        """Drop every cached MB match. Returns the number of rows
        removed. Called by `clickwheel fix --refresh-mb`."""
        cur = self.conn.execute("DELETE FROM mb_matches")
        self.conn.commit()
        return cur.rowcount

    def has_plex_art_lookup(self, folder: str, tracks_digest: str) -> bool:
        """True if the `fix` Plex fallback already looked up this folder
        while it held the same tracks."""
        row = self.conn.execute(
            "SELECT 1 FROM plex_art_lookups WHERE folder = ? AND tracks_digest = ?",
            (folder, tracks_digest),
        ).fetchone()
        return row is not None

    def save_plex_art_lookup(
        self, folder: str, tracks_digest: str, *, found: bool
    ) -> None:
        """Record a completed Plex fallback lookup. `found` is whether Plex
        had what the folder was missing."""
        self.conn.execute(
            """
            INSERT INTO plex_art_lookups (folder, tracks_digest, found)
            VALUES (?, ?, ?)
            ON CONFLICT(folder) DO UPDATE SET
                tracks_digest = excluded.tracks_digest,
                found = excluded.found,
                fetched_at = CURRENT_TIMESTAMP
            """,
            (folder, tracks_digest, int(found)),
        )
        self.conn.commit()

    def clear_plex_art_cache(self) -> int:
        """Forget every Plex fallback lookup. Returns the number of rows
        removed. Called by `clickwheel fix --refresh-mb`."""
        cur = self.conn.execute("DELETE FROM plex_art_lookups")
        self.conn.commit()
        return cur.rowcount

    def album_genres_complete(self, paths: list[str]) -> bool:
        """True if every indexed track in `paths` already has a non-empty
        `genre`. Used by the genre pass to skip albums that need no
        Last.fm call.
        """
        for batch in self.path_batches(paths):
            placeholders = ",".join("?" * len(batch))
            count = self.conn.execute(
                f"SELECT COUNT(*) FROM tracks WHERE path IN ({placeholders}) "
                "AND missing_since IS NULL AND genre IS NOT NULL AND TRIM(genre) != ''",
                batch,
            ).fetchone()[0]
            if count != len(batch):
                return False
        return True

    def get_genre_match(self, artist: str, album: str) -> dict | None:
        """Cached Last.fm genre for (artist, album), or None. Mirrors
        get_mb_match: status='matched' rows carry a genre string;
        status='unmatched' rows record Last.fm misses."""
        row = self.conn.execute(
            """
            SELECT status, genre, fetched_at
            FROM genre_matches
            WHERE artist = ? AND album = ?
            """,
            (artist, album),
        ).fetchone()
        return dict(row) if row else None

    def save_genre_match(self, artist: str, album: str, *, genre: str | None) -> None:
        """Cache a Last.fm genre lookup. `genre=None` records a
        definitive no-match."""
        status = "matched" if genre else "unmatched"
        self.conn.execute(
            """
            INSERT INTO genre_matches (artist, album, status, genre)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(artist, album) DO UPDATE SET
                status = excluded.status,
                genre = excluded.genre,
                fetched_at = CURRENT_TIMESTAMP
            """,
            (artist, album, status, genre),
        )
        self.conn.commit()

    def clear_genre_cache(self) -> int:
        """Drop every cached genre match. Called by
        `clickwheel fix --refresh-genres`."""
        cur = self.conn.execute("DELETE FROM genre_matches")
        self.conn.commit()
        return cur.rowcount

    def get_albums_by_artist(self, artist: str) -> list[dict]:
        """Return albums for a given artist with track counts and size.
        Playable tracks only — albums with all-missing tracks disappear."""
        rows = self.conn.execute(
            f"""
            SELECT
                album,
                COUNT(*) as tracks,
                SUM(file_size) as total_bytes,
                MIN(year) as year
            FROM tracks
            WHERE {ARTIST_NAME} = ?
              AND format != 'flac'
              AND missing_since IS NULL
            GROUP BY album
            ORDER BY year, album COLLATE NOCASE
        """,
            (artist,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_tracks_by_album(self, artist: str, album: str | None) -> list[dict]:
        """Return all tracks for a given artist/album. Playable tracks only.
        Used by `select` and `add_artist_to_playlist` flows; filtering here
        prevents dead refs from being added to new playlists."""
        rows = self.conn.execute(
            f"""
            SELECT * FROM tracks
            WHERE {ARTIST_NAME} = ?
              AND album IS ? AND format != 'flac'
              AND missing_since IS NULL
            ORDER BY disc_number, track_number
        """,
            (artist, album),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_flac_albums(self) -> list[dict]:
        """FLAC albums available to convert, with per-album conversion status.

        Unlike get_albums_by_artist (which excludes FLAC), this is the convert
        *source* list, so it INCLUDES format='flac'. `converted` counts source
        tracks already present in the transcodes cache.
        """
        rows = self.conn.execute(
            """
            SELECT
                COALESCE(NULLIF(t.album_artist, ''), t.artist) AS artist,
                t.album AS album,
                COUNT(*) AS tracks,
                SUM(t.file_size) AS total_bytes,
                SUM(CASE WHEN tr.source_path IS NOT NULL THEN 1 ELSE 0 END)
                    AS converted
            FROM tracks t
            LEFT JOIN transcodes tr ON tr.source_path = t.path
            WHERE t.format = 'flac' AND t.missing_since IS NULL
            GROUP BY COALESCE(NULLIF(t.album_artist, ''), t.artist), t.album
            ORDER BY COALESCE(NULLIF(t.album_artist, ''), t.artist) COLLATE NOCASE,
                     t.album COLLATE NOCASE
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_flac_tracks(
        self, artist: str | None = None, album: str | None = None
    ) -> list[dict]:
        """Source FLAC tracks to convert, optionally scoped by artist/album.

        INCLUDES format='flac' (the convert source); excludes missing-on-disk.
        """
        sql = ["SELECT * FROM tracks WHERE format = 'flac' AND missing_since IS NULL"]
        params: list[str] = []
        if artist is not None:
            sql.append("AND (album_artist = ? OR artist = ?)")
            params += [artist, artist]
        if album is not None:
            sql.append("AND album = ?")
            params.append(album)
        sql.append("ORDER BY disc_number, track_number")
        rows = self.conn.execute(" ".join(sql), params).fetchall()
        return [dict(r) for r in rows]

    @contextmanager
    def playlist_edit(self) -> Iterator[None]:
        """Hold one write transaction for the complete edit, including validation."""
        if self._editing_playlist:
            yield
            return
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            self._editing_playlist = True
            try:
                yield
            finally:
                self._editing_playlist = False

    def _finish_edit(
        self, playlist_id: int | None = None, *, removed: bool = False
    ) -> None:
        if playlist_id is not None:
            if removed:
                self._compact_positions(playlist_id)
            self.conn.execute(
                "UPDATE playlists SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (playlist_id,),
            )
        if not self._editing_playlist:
            self.conn.commit()

    def save_playlist(
        self,
        name: str,
        track_paths: list[str],
        description: str | None = None,
        *,
        overwrite: bool = True,
    ) -> bool | None:
        """Return whether a playlist was replaced, or None on a name conflict."""
        with self.playlist_edit():
            existing = self.conn.execute(
                "SELECT id FROM playlists WHERE name = ?", (name,)
            ).fetchone()
            if existing and not overwrite:
                return None
            paths = list(dict.fromkeys(track_paths))
            tracks: dict[str, int] = {}
            for batch in self.path_batches(paths):
                placeholders = ",".join("?" * len(batch))
                tracks.update(
                    self.conn.execute(
                        f"SELECT path, id FROM tracks WHERE path IN ({placeholders})",
                        batch,
                    )
                )
            unknown = [p for p in paths if p not in tracks]
            if unknown:
                raise UnknownPlaylistPathsError(unknown)
            if existing:
                pid = existing["id"]
                self.conn.execute(
                    "UPDATE playlists SET updated_at = CURRENT_TIMESTAMP, "
                    "description = COALESCE(?, description) WHERE id = ?",
                    (description, pid),
                )
                self.conn.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ?", (pid,)
                )
            else:
                pid = self.conn.execute(
                    "INSERT INTO playlists (name, description) VALUES (?, ?)",
                    (name, description),
                ).lastrowid
            self.conn.executemany(
                "INSERT INTO playlist_tracks (playlist_id, track_id, position) "
                "VALUES (?, ?, ?)",
                ((pid, tracks[path], i) for i, path in enumerate(paths)),
            )
            return existing is not None

    def get_playlist(
        self, name: str, *, limit: int = -1, offset: int = 0
    ) -> list[dict]:
        """Seek to the first requested position without scanning earlier pages."""
        rows = self.conn.execute(
            """
            SELECT t.* FROM playlist_tracks pt
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id = (SELECT id FROM playlists WHERE name = ?)
              AND pt.position >= ?
            ORDER BY pt.position LIMIT ?
            """,
            (name, offset, limit),
        )
        return [_playlist_track(r) for r in rows]

    def get_missing_tracks_in_playlist(self, name: str) -> list[dict]:
        """Tracks referenced by a playlist whose underlying file is flagged
        missing (file no longer on disk per the last scan)."""
        rows = self.conn.execute(
            """
            SELECT t.* FROM tracks t
            JOIN playlist_tracks pt ON t.id = pt.track_id
            JOIN playlists p ON pt.playlist_id = p.id
            WHERE p.name = ? AND t.missing_since IS NOT NULL
            ORDER BY pt.position
            """,
            (name,),
        ).fetchall()
        return [_playlist_track(r) for r in rows]

    def remove_missing_tracks_from_playlist(self, name: str) -> int:
        """Drop playlist references to tracks flagged missing on disk.
        Returns the number of references removed."""
        row = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?", (name,)
        ).fetchone()
        if not row:
            return 0
        pid = row["id"]
        before = self.conn.total_changes
        self.conn.execute(
            """
            DELETE FROM playlist_tracks WHERE playlist_id = ?
            AND track_id IN (
                SELECT id FROM tracks WHERE missing_since IS NOT NULL
            )
            """,
            (pid,),
        )
        removed = self.conn.total_changes - before
        self._finish_edit(pid if removed else None, removed=True)
        return removed

    def list_playlists(self) -> list[dict]:
        """Return all playlists with track counts and total size."""
        rows = self.conn.execute("""
            SELECT
                p.name,
                p.description,
                p.created_at,
                p.updated_at,
                COUNT(pt.track_id) as tracks,
                COALESCE(SUM(t.file_size), 0) as total_bytes
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON p.id = pt.playlist_id
            LEFT JOIN tracks t ON pt.track_id = t.id
            GROUP BY p.id
            ORDER BY p.name
        """).fetchall()
        return [dict(r) for r in rows]

    def get_playlist_description(self, name: str) -> str | None:
        """Return a playlist's description, or None if unset / no such playlist."""
        row = self.conn.execute(
            "SELECT description FROM playlists WHERE name = ?", (name,)
        ).fetchone()
        return row["description"] if row else None

    def set_playlist_description(self, name: str, description: str) -> bool:
        """Set a playlist's description. Returns False if no such playlist."""
        cur = self.conn.execute(
            "UPDATE playlists SET description = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE name = ?",
            (description, name),
        )
        self._finish_edit()
        return cur.rowcount > 0

    def delete_playlist(self, name: str) -> bool:
        """Delete a playlist by name. Returns True if it existed."""
        row = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?", (name,)
        ).fetchone()
        if not row:
            return False
        self.conn.execute(
            "DELETE FROM playlist_tracks WHERE playlist_id = ?",
            (row["id"],),
        )
        self.conn.execute("DELETE FROM playlists WHERE id = ?", (row["id"],))
        self.conn.commit()
        return True

    def add_artist_to_playlist(self, playlist_name: str, artist: str) -> int:
        """Add all tracks by an artist to a playlist. Returns count added."""
        playlist = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?",
            (playlist_name,),
        ).fetchone()
        if not playlist:
            self.conn.execute(
                "INSERT INTO playlists (name) VALUES (?)",
                (playlist_name,),
            )
            playlist = self.conn.execute(
                "SELECT id FROM playlists WHERE name = ?",
                (playlist_name,),
            ).fetchone()

        pid = playlist["id"]
        max_pos = self.conn.execute(
            "SELECT COALESCE(MAX(position), -1) FROM playlist_tracks "
            "WHERE playlist_id = ?",
            (pid,),
        ).fetchone()[0]

        tracks = self.conn.execute(
            f"""
            SELECT id FROM tracks
            WHERE {ARTIST_NAME} = ?
              AND format != 'flac'
              AND missing_since IS NULL
              AND id NOT IN (
                SELECT track_id FROM playlist_tracks
                WHERE playlist_id = ?
              )
            """,
            (artist, pid),
        ).fetchall()

        for i, t in enumerate(tracks):
            self.conn.execute(
                "INSERT INTO playlist_tracks "
                "(playlist_id, track_id, position) "
                "VALUES (?, ?, ?)",
                (pid, t["id"], max_pos + 1 + i),
            )

        self._finish_edit(pid if tracks else None)
        return len(tracks)

    def remove_artist_from_playlist(self, playlist_name: str, artist: str) -> int:
        """Remove all tracks by an artist from a playlist. Returns count."""
        row = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?",
            (playlist_name,),
        ).fetchone()
        if not row:
            return 0
        pid = row["id"]

        removed = self.conn.execute(
            f"""
            DELETE FROM playlist_tracks WHERE playlist_id = ?
            AND track_id IN (SELECT id FROM tracks WHERE {ARTIST_NAME} = ?)
            """,
            (pid, artist),
        ).rowcount
        self._finish_edit(pid if removed else None, removed=True)
        return removed

    def add_tracks_to_playlist(self, playlist_name: str, track_paths: list[str]) -> int:
        """Append specific tracks (by path) to a playlist, preserving the
        given order. Skips FLAC, files flagged missing, and tracks already
        in the playlist. Creates the playlist if it doesn't exist. Returns
        the number of tracks actually added."""
        playlist = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?",
            (playlist_name,),
        ).fetchone()
        if not playlist:
            self.conn.execute(
                "INSERT INTO playlists (name) VALUES (?)",
                (playlist_name,),
            )
            playlist = self.conn.execute(
                "SELECT id FROM playlists WHERE name = ?",
                (playlist_name,),
            ).fetchone()

        pid = playlist["id"]
        existing = {
            r["track_id"]
            for r in self.conn.execute(
                "SELECT track_id FROM playlist_tracks WHERE playlist_id = ?",
                (pid,),
            ).fetchall()
        }
        pos = self.conn.execute(
            "SELECT COALESCE(MAX(position), -1) FROM playlist_tracks "
            "WHERE playlist_id = ?",
            (pid,),
        ).fetchone()[0]

        added = 0
        for path in track_paths:
            row = self.conn.execute(
                "SELECT id FROM tracks WHERE path = ? "
                "AND format != 'flac' AND missing_since IS NULL",
                (path,),
            ).fetchone()
            if row is None:
                continue
            tid = row["id"]
            if tid in existing:
                continue
            pos += 1
            self.conn.execute(
                "INSERT INTO playlist_tracks "
                "(playlist_id, track_id, position) "
                "VALUES (?, ?, ?)",
                (pid, tid, pos),
            )
            existing.add(tid)
            added += 1

        self._finish_edit(pid if added else None)
        return added

    def remove_tracks_from_playlist(
        self, playlist_name: str, track_paths: list[str]
    ) -> int:
        """Remove specific tracks (by path) from a playlist. Returns the
        number of references removed (0 if the playlist doesn't exist or
        none of the paths were in it)."""
        row = self.conn.execute(
            "SELECT id FROM playlists WHERE name = ?",
            (playlist_name,),
        ).fetchone()
        if not row:
            return 0
        pid = row["id"]

        before = self.conn.total_changes
        for path in track_paths:
            self.conn.execute(
                """
                DELETE FROM playlist_tracks WHERE playlist_id = ?
                AND track_id IN (SELECT id FROM tracks WHERE path = ?)
                """,
                (pid, path),
            )
        removed = self.conn.total_changes - before
        self._finish_edit(pid if removed else None, removed=True)
        return removed

    def get_playlist_size(self, name: str) -> int:
        """Return total size in bytes of a playlist."""
        row = self.conn.execute(
            """
            SELECT COALESCE(SUM(t.file_size), 0) as total
            FROM tracks t
            JOIN playlist_tracks pt ON t.id = pt.track_id
            JOIN playlists p ON pt.playlist_id = p.id
            WHERE p.name = ?
            """,
            (name,),
        ).fetchone()
        return row["total"] if row else 0

    def get_playlist_artists(self, name: str) -> list[dict]:
        """Return artists in a playlist with track counts and size.

        Group by the distinct alias to avoid colliding with playlists.name.
        """
        rows = self.conn.execute(
            f"""
            SELECT
                {ARTIST_NAME} AS artist_name,
                COUNT(*) as tracks,
                SUM(t.file_size) as total_bytes
            FROM tracks t
            JOIN playlist_tracks pt ON t.id = pt.track_id
            JOIN playlists p ON pt.playlist_id = p.id
            WHERE p.name = ?
            GROUP BY artist_name
            ORDER BY artist_name COLLATE NOCASE
            """,
            (name,),
        ).fetchall()
        return [
            {
                "name": r["artist_name"],
                "tracks": r["tracks"],
                "total_bytes": r["total_bytes"],
            }
            for r in rows
        ]

    def get_scan_meta(self, key: str) -> str | None:
        """Get a scan metadata value."""
        row = self.conn.execute(
            "SELECT value FROM scan_meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_scan_meta(self, key: str, value: str) -> None:
        """Set a scan metadata value."""
        self.conn.execute(
            "INSERT INTO scan_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = ?",
            (key, value, value),
        )
        self.conn.commit()

    def get_track_mtime(self, path: str) -> tuple[float | None, int | None]:
        """Return (mtime, file_size) for a track, or (None, None) if not found."""
        row = self.conn.execute(
            "SELECT mtime, file_size FROM tracks WHERE path = ?", (path,)
        ).fetchone()
        if row:
            return row["mtime"], row["file_size"]
        return None, None

    def get_all_tracked_paths(self) -> set[str]:
        """Return all track paths currently in the database."""
        rows = self.conn.execute(
            "SELECT path FROM tracks WHERE missing_since IS NULL"
        ).fetchall()
        return {row["path"] for row in rows}

    def mark_missing(self, paths: set[str]) -> int:
        """Mark tracks as missing. Returns count marked."""
        if not paths:
            return 0
        count = 0
        for path in paths:
            self.conn.execute(
                "UPDATE tracks SET missing_since = CURRENT_TIMESTAMP "
                "WHERE path = ? AND missing_since IS NULL",
                (path,),
            )
            count += 1
        self.conn.commit()
        return count

    def clear_missing(self, path: str) -> None:
        """Clear the missing flag for a track that reappeared."""
        self.conn.execute(
            "UPDATE tracks SET missing_since = NULL WHERE path = ?",
            (path,),
        )

    # ------------------------------------------------------------------
    # Apple Music song-id cache (path → catalog/library song ID)
    # ------------------------------------------------------------------

    def get_apple_music_song(self, track_path: str) -> dict | None:
        """Return the cached Apple Music song mapping for a track path,
        or None if not yet matched. Result has keys: song_id, kind,
        confidence, storefront, matched_at."""
        row = self.conn.execute(
            "SELECT song_id, kind, confidence, storefront, matched_at "
            "FROM apple_music_song_map WHERE track_path = ?",
            (track_path,),
        ).fetchone()
        return dict(row) if row else None

    def upsert_apple_music_song(
        self,
        track_path: str,
        song_id: str,
        kind: str,
        confidence: float,
        storefront: str,
    ) -> None:
        """Insert or replace the song mapping for a track. Updates
        matched_at to CURRENT_TIMESTAMP on every call so the cache age
        is meaningful."""
        self.conn.execute(
            """
            INSERT INTO apple_music_song_map
                (track_path, song_id, kind, confidence, storefront, matched_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(track_path) DO UPDATE SET
                song_id = excluded.song_id,
                kind = excluded.kind,
                confidence = excluded.confidence,
                storefront = excluded.storefront,
                matched_at = CURRENT_TIMESTAMP
            """,
            (track_path, song_id, kind, confidence, storefront),
        )
        self.conn.commit()

    def clear_apple_music_song(self, track_path: str) -> None:
        """Drop the cached mapping for a track (e.g. user wants to
        force a re-match because tags changed)."""
        self.conn.execute(
            "DELETE FROM apple_music_song_map WHERE track_path = ?", (track_path,)
        )
        self.conn.commit()

    def get_track_path_by_apple_song_id(
        self, song_id: str, storefront: str | None = None
    ) -> str | None:
        """Reverse the song_map: given an Apple Music song id, find the
        local track path that previously matched to it. Pass
        `storefront` to scope to a single region; omit to accept any.

        When multiple paths map to the same song_id (rare but possible
        — duplicates across albums, re-tagged files), the highest-
        confidence row wins, breaking ties by most-recent match.
        """
        sql = """
            SELECT m.track_path FROM apple_music_song_map m
            JOIN tracks t ON t.path = m.track_path
            WHERE m.song_id = ? AND t.missing_since IS NULL
        """
        params = [song_id]
        if storefront:
            sql += " AND m.storefront = ?"
            params.append(storefront)
        row = self.conn.execute(
            sql + " ORDER BY m.confidence DESC, m.matched_at DESC LIMIT 1",
            params,
        ).fetchone()
        return row["track_path"] if row else None

    def find_track_by_artist_title(
        self, artist: str, title: str, album: str = ""
    ) -> str | None:
        """Look up a local track path by metadata, case-insensitive.

        Exact-match-first: artist + title match (and album if given).
        Returns the first hit; callers wanting fuzzy fallback should
        check None and fall through to their own scorer. Used by the
        Apple Music pull to resolve catalog hits to local files when
        the song_map cache doesn't have the mapping yet.
        """
        norm_artist = fold_text(artist)
        norm_title = fold_text(title)
        if not norm_artist or not norm_title:
            return None
        if album:
            norm_album = fold_text(album)
            row = self.conn.execute(
                "SELECT path FROM tracks "
                "WHERE missing_since IS NULL AND fold_text(artist) = ? "
                "AND fold_text(title) = ? "
                "AND fold_text(album) = ? LIMIT 1",
                (norm_artist, norm_title, norm_album),
            ).fetchone()
            if row:
                return row["path"]
        row = self.conn.execute(
            "SELECT path FROM tracks WHERE missing_since IS NULL "
            "AND fold_text(artist) = ? "
            "AND fold_text(title) = ? "
            "LIMIT 1",
            (norm_artist, norm_title),
        ).fetchone()
        return row["path"] if row else None

    def fuzzy_find_track(
        self,
        artist: str,
        title: str,
        album: str = "",
        min_confidence: float = 0.85,
    ) -> tuple[str | None, float]:
        """Fuzzy-match an Apple Music track against the local index.

        Filters candidates by lowercase artist substring overlap, then
        scores each by the same composite-confidence formula used in
        the catalog push (title 55%, artist 35%, album 10%). Returns
        (path, confidence) for the best candidate above the threshold,
        or (None, 0.0).
        """
        from difflib import SequenceMatcher

        if not title:
            return (None, 0.0)
        norm_artist = fold_text(artist)
        norm_title = fold_text(title)
        norm_album = fold_text(album)
        # Restrict candidate pool to rows whose lowercase artist contains
        # any 4+ char run from the target artist (or title if no artist).
        # This keeps the in-memory candidate set small for big libraries.
        key = norm_artist or norm_title
        if len(key) < 3:
            return (None, 0.0)
        needle = key[:6]
        rows = self.conn.execute(
            "SELECT path, artist, title, album FROM tracks "
            "WHERE missing_since IS NULL AND "
            "(instr(fold_text(artist), ?) OR instr(fold_text(title), ?))",
            (needle, needle),
        ).fetchall()
        best_path: str | None = None
        best_score = 0.0

        def _r(a: str, b: str) -> float:
            if not a or not b:
                return 0.0
            return SequenceMatcher(None, a, b).ratio()

        for r in rows:
            t_score = _r(norm_title, fold_text(r["title"]))
            a_score = _r(norm_artist, fold_text(r["artist"]))
            al_score = _r(norm_album, fold_text(r["album"]))
            score = 0.55 * t_score + 0.35 * a_score + 0.10 * al_score
            if score > best_score:
                best_score = score
                best_path = r["path"]
        if best_score < min_confidence:
            return (None, 0.0)
        return (best_path, best_score)

    def close(self) -> None:
        self.conn.close()
