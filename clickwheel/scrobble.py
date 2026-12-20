"""Last.fm scrobbling — read iPod play counts and submit to Last.fm."""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pylast

logger = logging.getLogger(__name__)

# Last.fm rejects scrobbles older than 14 days
MAX_SCROBBLE_AGE_SECONDS = 14 * 24 * 3600

# Last.fm allows up to 50 scrobbles per batch
BATCH_SIZE = 50


@dataclass
class PendingScrobble:
    """A play that should be scrobbled."""

    artist: str
    title: str
    album: str | None
    timestamp: int  # Unix timestamp when track started playing
    duration: int  # Duration in seconds


def read_ipod_plays(
    ipod_mount: Path,
) -> list[PendingScrobble]:
    """Read recent plays from iPod and return scrobble candidates.

    Reads the Play Counts file and correlates with iTunesDB track metadata.
    Estimates start timestamps by working backward from last_played using
    track duration.
    """
    from clickwheel.ipod import get_ipod_tracks, read_ipod, read_play_counts
    from clickwheel.ipod.itunesdb_parser.playcounts import merge_playcounts

    play_counts = read_play_counts(ipod_mount)
    if play_counts is None:
        logger.info("No Play Counts file on iPod — nothing played since last sync")
        return []

    ipod_db = read_ipod(ipod_mount)
    tracks = get_ipod_tracks(ipod_db)

    if not tracks:
        logger.warning("No tracks found in iTunesDB")
        return []

    merge_playcounts(tracks, play_counts)

    scrobbles: list[PendingScrobble] = []
    now = int(time.time())

    for track in tracks:
        recent = track.get("recent_playcount", 0)
        if recent <= 0:
            continue

        artist = track.get("artist", "")
        title = track.get("title", "")
        if not artist or not title:
            continue

        album = track.get("album")
        duration_ms = track.get("length", 0) or track.get("duration", 0) or 0
        duration_s = duration_ms // 1000 if duration_ms > 1000 else duration_ms

        # Skip tracks under 30 seconds (Last.fm won't accept them)
        if duration_s < 30:
            continue

        last_played = track.get("lastPlayed", 0)
        if last_played <= 0:
            last_played = now

        # Estimate timestamps for each play, working backward
        for i in range(recent):
            estimated_start = last_played - (duration_s * (recent - i))
            # Don't scrobble plays older than 14 days
            if now - estimated_start > MAX_SCROBBLE_AGE_SECONDS:
                logger.debug(
                    "Skipping old play: %s - %s (%.0f days ago)",
                    artist,
                    title,
                    (now - estimated_start) / 86400,
                )
                continue

            scrobbles.append(
                PendingScrobble(
                    artist=artist,
                    title=title,
                    album=album,
                    timestamp=estimated_start,
                    duration=duration_s,
                )
            )

    scrobbles.sort(key=lambda s: s.timestamp)
    return scrobbles


def cache_scrobbles(
    db_conn: sqlite3.Connection, scrobbles: list[PendingScrobble]
) -> int:
    """Store scrobbles in the cache, skipping duplicates. Returns count added."""
    added = 0
    with db_conn:
        for s in scrobbles:
            added += db_conn.execute(
                """
                INSERT INTO scrobble_cache
                    (artist, album, title, timestamp, duration_seconds)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(artist, title, timestamp) DO NOTHING
                """,
                (s.artist, s.album, s.title, s.timestamp, s.duration),
            ).rowcount
    return added


def get_pending_scrobbles(db_conn: sqlite3.Connection) -> list[dict]:
    """Get all retryable scrobbles from the cache, oldest first."""
    rows = db_conn.execute(
        """
        SELECT id, artist, album, title, timestamp, duration_seconds
        FROM scrobble_cache
        WHERE submitted = 0 AND submission_started_at IS NULL
        ORDER BY timestamp ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_unconfirmed_count(db_conn: sqlite3.Connection) -> int:
    """Includes active requests and sends whose outcome could not be persisted."""
    return int(
        db_conn.execute(
            "SELECT COUNT(*) FROM scrobble_cache WHERE submitted = 0 "
            "AND submission_started_at IS NOT NULL"
        ).fetchone()[0]
    )


def _claim_batch(db_conn: sqlite3.Connection, pending: list[dict]) -> list[dict]:
    # Commit before network I/O. Another submitter may have read the same
    # snapshot, so only send rows this transaction actually changed.
    claimed = []
    with db_conn:
        for play in pending:
            updated = db_conn.execute(
                "UPDATE scrobble_cache SET submission_started_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND submitted = 0 AND submission_started_at IS NULL",
                (play["id"],),
            )
            if updated.rowcount:
                claimed.append(play)
    return claimed


def _finish_batch(
    db_conn: sqlite3.Connection, batch: list[dict], *, sent: bool
) -> None:
    # Retry local bookkeeping once, never the remote request. A durable
    # claim protects against replay if both attempts fail or we exit early.
    update = "submitted = 1, submitted_at = CURRENT_TIMESTAMP, " if sent else ""
    for attempt in range(2):
        try:
            with db_conn:
                db_conn.executemany(
                    f"UPDATE scrobble_cache SET {update}submission_started_at = NULL "
                    "WHERE id = ? AND submitted = 0",
                    [(play["id"],) for play in batch],
                )
            return
        except sqlite3.Error:
            if attempt:
                logger.error(
                    "Could not update the Last.fm cache. Batch held for verification."
                )


def _safe_to_retry(exc: Exception) -> bool:
    import pylast

    # pylast wraps transport errors from different HTTP clients. A connection
    # failure precedes the request. A read timeout may follow an accepted POST.
    if isinstance(exc, pylast.WSError):
        # pylast uses the same exception for explicit API rejections and
        # HTTP server errors. A gateway can fail after forwarding the POST.
        return str(exc.get_id()) not in {"500", "502", "503", "504"}
    cause = getattr(exc, "underlying_error", exc)
    return (
        type(cause).__name__ in {"ConnectError", "ConnectTimeout", "PoolTimeout"}
        or isinstance(cause, ConnectionRefusedError)
        or type(cause) is OSError
    )


def submit_scrobbles(
    api_key: str,
    api_secret: str,
    username: str,
    scrobbles: list[dict],
    db_conn: sqlite3.Connection,
    session_key: str = "",
) -> tuple[int, int]:
    """Submit scrobbles to Last.fm in batches.

    Returns (submitted_count, error_count).
    """
    import pylast

    network = pylast.LastFMNetwork(
        api_key=api_key,
        api_secret=api_secret,
        username=username,
        session_key=session_key,
    )

    submitted = 0
    errors = 0

    for i in range(0, len(scrobbles), BATCH_SIZE):
        batch = _claim_batch(db_conn, scrobbles[i : i + BATCH_SIZE])
        if not batch:
            continue

        scrobble_dicts = [
            {
                "artist": s["artist"],
                "title": s["title"],
                "timestamp": s["timestamp"],
                "album": s.get("album") or "",
                "duration": int(s.get("duration_seconds") or 0),
            }
            for s in batch
        ]

        try:
            network.scrobble_many(scrobble_dicts)
        except Exception as exc:
            if _safe_to_retry(exc):
                _finish_batch(db_conn, batch, sent=False)
                errors += len(batch)
            else:
                logger.warning(
                    "Last.fm delivery unconfirmed. Batch held for verification."
                )
        else:
            submitted += len(batch)
            _finish_batch(db_conn, batch, sent=True)

    return submitted, errors


def authenticate_lastfm(
    api_key: str, api_secret: str
) -> tuple[str, pylast.SessionKeyGenerator]:
    """Run the Last.fm web auth flow.

    Opens the user's browser to authorize clickwheel and returns the
    ``(auth_url, session_key_generator)`` pair; the caller passes both to
    ``complete_lastfm_auth`` once the user has approved in their browser.
    """
    import webbrowser

    import pylast

    network = pylast.LastFMNetwork(
        api_key=api_key,
        api_secret=api_secret,
    )
    sg = pylast.SessionKeyGenerator(network)
    url = sg.get_web_auth_url()

    webbrowser.open(url)
    return url, sg


def complete_lastfm_auth(sg, url: str) -> str:
    """Complete the auth flow after the user has approved in their browser."""
    return sg.get_web_auth_session_key(url)


def get_lastfm_profile(api_key: str, api_secret: str, username: str) -> dict | None:
    """Fetch basic Last.fm user profile info."""
    try:
        import pylast

        network = pylast.LastFMNetwork(
            api_key=api_key,
            api_secret=api_secret,
        )
        user = network.get_user(username)
        return {
            "name": user.get_name(),
            "playcount": user.get_playcount(),
            "url": f"https://www.last.fm/user/{username}",
        }
    except Exception:
        logger.exception("Failed to fetch Last.fm profile")
        return None
