"""clickwheel CLI — command definitions."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import typer
from tqdm import tqdm

from clickwheel import __version__, actions
from clickwheel.actions import (
    AppleMusicAppleScriptError,
    AppleMusicAuthError,
    AppleMusicExtraNotInstalledError,
    AppleMusicKeyFileError,
    AppleMusicNoMatchesError,
    AppleMusicNotConfiguredError,
    AppleMusicPlaylistNotFoundError,
    AppleMusicUnreachableError,
    EjectFailedError,
    FfmpegNotFoundError,
    IpodNotFoundError,
    LibraryNotFoundError,
    PlaylistAlreadyExistsError,
    PlaylistNotFoundError,
    PlexExtraNotInstalledError,
    PlexNotConfiguredError,
    PlexPathRemapError,
    PlexPlaylistNotFoundError,
    PlexSectionNotFoundError,
    PlexSmartPlaylistError,
    PlexUnreachableError,
    ScanProgress,
    SyncEvent,
)
from clickwheel.autoscan import maybe_auto_scan
from clickwheel.config import Config, load_config
from clickwheel.db import Database
from clickwheel.output import (
    confirm,
    dim,
    error,
    info,
    live_table,
    print_panel,
    print_table,
    spinner,
    status,
    success,
    table,
    warn,
)

app = typer.Typer(
    name="clickwheel",
    help="Sync your music library to a classic iPod.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        info(f"clickwheel {__version__}")
        raise typer.Exit()


def _check_macos() -> None:
    """Exit if not running on macOS."""
    import sys

    if sys.platform != "darwin":
        error("clickwheel requires macOS. iPod sync depends on macOS disk utilities.")
        raise typer.Exit(1)


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", "-v", help="Show version", callback=_version_callback
    ),
) -> None:
    """clickwheel — sync your music library to a classic iPod."""


@app.command(rich_help_panel="Library")
def scan(
    full: bool = typer.Option(
        False, "--full", "-f", help="Rescan everything from scratch"
    ),
    stats_only: bool = typer.Option(
        False, "--stats", help="Show library stats without scanning again"
    ),
) -> None:
    """Scan your music library and check for missing info."""
    cfg = load_config()
    db = Database(cfg.db_path)

    if stats_only:
        stats = db.get_stats()
        if stats["total_tracks"] == 0:
            warn("No music found. Run `clickwheel scan` first.")
            db.close()
            raise typer.Exit(1)
        formats = db.get_format_breakdown()
        db.close()
        info("")
        _print_stats(stats, formats, 0)
        return

    bar_fmt = "{desc}: {n_fmt}{unit}"
    discovery = tqdm(unit=" files", desc="Finding audio files", bar_format=bar_fmt)
    scan_bar: tqdm | None = None

    def _on_found(count: int) -> None:
        discovery.n = count
        discovery.refresh()

    def _on_progress(p: ScanProgress) -> None:
        nonlocal scan_bar
        if scan_bar is None:
            discovery.close()
            info(f"Found {p.total:,} tracks")
            scan_bar = tqdm(total=p.total, desc="Scanning", unit="file")
        scan_bar.n = p.current
        scan_bar.refresh()

    try:
        result = actions.scan_library(
            cfg, db, full=full, on_found=_on_found, on_progress=_on_progress
        )
    except LibraryNotFoundError as exc:
        discovery.close()
        if scan_bar:
            scan_bar.close()
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    if scan_bar is None:
        discovery.close()
    else:
        scan_bar.close()

    stats = db.get_stats()
    formats = db.get_format_breakdown()
    db.close()

    info("")
    if not result.errors:
        _print_scan_delta(result, full)
    _print_stats(stats, formats, result.errors)
    if result.errors:
        raise typer.Exit(1)
    dim("Run `clickwheel select` to pick music for your iPod.")


@app.command(rich_help_panel="Library")
def fix(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be done without making changes"
    ),
    refresh_mb: bool = typer.Option(
        False,
        "--refresh-mb",
        help="Re-query MusicBrainz and the Plex fallback, ignoring the cache. "
        "Use after a known-bad cached match.",
    ),
    refresh_genres: bool = typer.Option(
        False,
        "--refresh-genres",
        help="Re-query Last.fm for genres, ignoring the cache.",
    ),
    artist: str = typer.Argument(
        None, help="Artist folder name to target (default: entire library)"
    ),
) -> None:
    """Fill in missing album art, genres, and other track details."""
    cfg = load_config()

    target = str(cfg.music_dir / artist) if artist else str(cfg.music_dir)

    if dry_run:
        status("Dry run — would clean up metadata:")
        info(f"  Target: {target}")
        info("  Steps: repair albumartist, fetch art + year, fetch genres")
        if refresh_mb:
            info("  MusicBrainz and Plex caches: will be cleared before lookups")
        if refresh_genres:
            info("  Genre cache: will be cleared before lookups")
        return

    _run_fix(cfg, target, refresh_mb=refresh_mb, refresh_genres=refresh_genres)


@app.command(rich_help_panel="iPod")
def select(
    playlist_name: str = typer.Option("ipod", "--name", "-n", help="Playlist name"),
    description: str = typer.Option(
        "", "--description", "-d", help="Optional playlist description"
    ),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Pick artists and albums for your iPod."""
    import questionary

    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)
    artists = actions.list_artists(db)

    if not artists:
        warn("No music found. Run `clickwheel scan` first.")
        db.close()
        raise typer.Exit(1)

    capacity = cfg.ipod_capacity_bytes
    status(
        f"{len(artists)} artists available | iPod capacity: {cfg.ipod_capacity_gb} GB"
    )
    info("")

    choices = [
        questionary.Choice(
            title=(
                f"{a['name']}  "
                f"({a['tracks']} tracks, "
                f"{_fmt_size(a['total_bytes'] or 0)})"
            ),
            value=a["name"],
        )
        for a in artists
    ]

    selected_names = questionary.checkbox(
        "Select artists for your iPod (space to toggle, enter to confirm):",
        choices=choices,
    ).ask()

    if selected_names is None:
        db.close()
        raise typer.Exit(0)

    selected_paths: list[str] = []
    seen_paths: set[str] = set()
    for name in selected_names:
        artist_paths = actions.collect_tracks_for_artist(db, name)
        new = [p for p in artist_paths if p not in seen_paths]
        seen_paths.update(new)
        selected_paths.extend(new)
        confirm(f"+ {name}: {len(new)} tracks")

    selected_size = actions.calc_size_of_paths(db, selected_paths)
    _print_capacity_bar(selected_size, capacity)

    if selected_size > capacity:
        over = selected_size - capacity
        warn(f"Over capacity by {_fmt_size(over)}.")

    if selected_paths:
        actions.save_playlist(db, playlist_name, selected_paths, description or None)
        success(
            f"Playlist '{playlist_name}' saved — "
            f"{len(selected_paths)} tracks, {_fmt_size(selected_size)}"
        )

    db.close()


@app.command(rich_help_panel="Library")
def convert(
    artist: str = typer.Option(
        "", "--artist", "-a", help="Convert FLAC for this artist"
    ),
    album: str = typer.Option(
        "", "--album", help="Restrict to this album (use with --artist)"
    ),
    all_flac: bool = typer.Option(
        False, "--all-flac", help="Convert every FLAC album in the library"
    ),
    bitrate: int = typer.Option(
        0, "--bitrate", help="MP3 CBR kbps (default: config transcode_bitrate)"
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-convert even if already converted"
    ),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Convert FLAC albums to iPod-playable MP3."""
    from clickwheel.transcode import find_ffmpeg

    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    if find_ffmpeg() is None:
        error("ffmpeg not found. Install it with: brew install ffmpeg")
        db.close()
        raise typer.Exit(1)

    if album and not artist and not all_flac:
        warn("--album is ignored without --artist; opening the album picker.")

    scopes: list[dict] = []
    if all_flac:
        pass  # resolved by the all_flac flag below
    elif artist:
        scopes = [{"artist": artist, "album": album or None}]
    else:
        import questionary

        albums = actions.list_convertible_albums(db)
        if not albums:
            warn("No FLAC albums found to convert.")
            db.close()
            raise typer.Exit(0)
        choices = [
            questionary.Choice(
                title=(
                    f"{a['artist']} — {a['album']}  "
                    f"({a['tracks']} tracks, {_fmt_size(a['total_bytes'] or 0)})"
                    + ("  ✓ converted" if a["converted"] >= a["tracks"] else "")
                ),
                value={"artist": a["artist"], "album": a["album"]},
            )
            for a in albums
        ]
        picked = questionary.checkbox(
            "Select FLAC albums to convert (space to toggle, enter to confirm):",
            choices=choices,
        ).ask()
        if not picked:
            db.close()
            raise typer.Exit(0)
        scopes = picked

    use_bitrate = bitrate or cfg.transcode_bitrate
    sources = actions.resolve_flac_sources(
        db, scopes=None if all_flac else scopes, all_flac=all_flac
    )
    if not sources:
        warn("No FLAC tracks matched.")
        db.close()
        raise typer.Exit(0)

    status(f"Converting {len(sources)} tracks to MP3 @ {use_bitrate} kbps")
    dim(f"Output: {cfg.transcode_dir}")

    try:
        with tqdm(total=len(sources), desc="Transcoding", unit="track") as bar:
            result = actions.convert_tracks(
                cfg,
                db,
                scopes=None if all_flac else scopes,
                all_flac=all_flac,
                bitrate=use_bitrate,
                force=force,
                progress_callback=lambda done, _total: bar.update(done - bar.n),
            )
    except FfmpegNotFoundError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    (warn if result.failed else success)(
        f"Converted {len(result.converted)}, "
        f"skipped {len(result.skipped)} (already current), "
        f"failed {len(result.failed)}."
    )
    for f in result.failed:
        warn(f"  ✗ {f['path']}: {f['reason']}")
    if result.converted or result.skipped:
        dim("Add them to the iPod with `clickwheel select` or `clickwheel sync`.")
    db.close()
    if result.failed:
        raise typer.Exit(1)


@app.command(rich_help_panel="Playlists")
def playlist(
    name: str = typer.Argument(None, help="Playlist name to show details"),
) -> None:
    """Show your saved playlists."""
    cfg = load_config()
    db = Database(cfg.db_path)

    if name:
        try:
            tracks = actions.get_playlist(db, name)
        except PlaylistNotFoundError as exc:
            error(str(exc))
            db.close()
            raise typer.Exit(1) from exc

        t = table(title=f"Playlist: {name}")
        t.add_column("#", style="dim", width=5)
        t.add_column("Artist")
        t.add_column("Album")
        t.add_column("Title")
        t.add_column("Size", justify="right")

        total_size = 0
        for i, tr in enumerate(tracks, 1):
            size_mb = (tr["file_size"] or 0) / (1024 * 1024)
            total_size += tr["file_size"] or 0
            t.add_row(
                str(i),
                tr["artist"] or "?",
                tr["album"] or "?",
                tr["title"] or "?",
                f"{size_mb:.1f} MB",
            )

        print_table(t)
        desc = actions.get_playlist_description(db, name)
        if desc:
            dim(desc)
        total_gb = total_size / (1024 * 1024 * 1024)
        status(f"\n{len(tracks)} tracks, {total_gb:.1f} GB")
    else:
        playlists = actions.list_playlists(db)
        if not playlists:
            warn("No playlists yet. Run `clickwheel select` to create one.")
            db.close()
            return

        t = table(title="Playlists")
        t.add_column("Name")
        t.add_column("Description")
        t.add_column("Tracks", justify="right")
        t.add_column("Size", justify="right")
        t.add_column("Updated")

        for p in playlists:
            size_gb = (p["total_bytes"] or 0) / (1024 * 1024 * 1024)
            t.add_row(
                p["name"],
                p["description"] or "",
                str(p["tracks"]),
                f"{size_gb:.1f} GB",
                p["updated_at"],
            )

        print_table(t)

    db.close()


@app.command(rich_help_panel="Playlists")
def delete(
    playlist_name: str = typer.Argument(..., help="Playlist to delete"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
) -> None:
    """Delete a saved playlist."""
    cfg = load_config()
    db = Database(cfg.db_path)

    try:
        tracks = actions.get_playlist(db, playlist_name)
    except PlaylistNotFoundError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    if not force:
        warn(f"This will delete playlist '{playlist_name}' ({len(tracks)} tracks).")
        if not typer.confirm("Are you sure?", default=False):
            info("Cancelled.")
            db.close()
            return

    actions.delete_playlist(db, playlist_name)
    success(f"Deleted playlist '{playlist_name}'.")
    db.close()


@app.command(rich_help_panel="Playlists")
def heal(
    playlist_name: str = typer.Argument(..., help="Playlist to heal"),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Drop playlist references to tracks no longer on disk.

    Uses the missing-since flag set by `clickwheel scan`. Run a scan
    first if you want freshness; pass --no-scan to skip the autoscan
    if you've already scanned recently.
    """
    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    try:
        result = actions.heal_playlist(db, playlist_name)
    except PlaylistNotFoundError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    if result["dropped"] == 0:
        confirm(
            f"'{playlist_name}' has no dead references "
            f"({result['remaining']} tracks intact)."
        )
        db.close()
        return

    success(
        f"Dropped {result['dropped']} dead reference(s) from "
        f"'{playlist_name}' ({result['remaining']} tracks remaining)."
    )
    if result["dropped_tracks"]:
        info("")
        t = table(title="Dropped tracks")
        t.add_column("Artist")
        t.add_column("Album")
        t.add_column("Title")
        for tr in result["dropped_tracks"][:20]:
            t.add_row(tr["artist"] or "?", tr["album"] or "?", tr["title"] or "?")
        if len(result["dropped_tracks"]) > 20:
            t.add_row("...", f"+ {len(result['dropped_tracks']) - 20} more", "")
        print_table(t)
        dim(
            "Re-add the artist with `clickwheel edit "
            f'{playlist_name} --add "<Artist>"` if needed.'
        )
    db.close()


@app.command(rich_help_panel="Playlists")
def edit(
    playlist_name: str = typer.Argument("ipod", help="Playlist to edit"),
    add: list[str] = typer.Option([], "--add", "-a", help="Artist to add"),
    remove: list[str] = typer.Option([], "--remove", "-r", help="Artist to remove"),
    add_track: list[str] = typer.Option(
        [], "--add-track", help="Track path to add (repeatable)"
    ),
    remove_track: list[str] = typer.Option(
        [], "--remove-track", help="Track path to remove (repeatable)"
    ),
    description: str = typer.Option(
        "", "--description", "-d", help="Set the playlist description"
    ),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Add or remove artists or individual tracks from a playlist."""
    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    # Non-interactive mode: --add / --remove / --add-track / --remove-track
    # / --description flags
    if add or remove or add_track or remove_track or description:
        capacity = cfg.ipod_capacity_bytes

        try:
            edits = actions.edit_playlist(
                db,
                playlist_name,
                add=add,
                remove=remove,
                add_track=add_track,
                remove_track=remove_track,
                description=description,
            )
        except actions.PathsNotFoundError as exc:
            error(str(exc))
            for path in exc.unknown_paths:
                warn(f"  {path}")
            db.close()
            raise typer.Exit(1) from None
        except (actions.PlaylistNotFoundError, sqlite3.Error) as exc:
            error(f"Playlist unchanged. {exc}")
            db.close()
            raise typer.Exit(1) from None

        for artist, added in edits.added_artists:
            if added:
                confirm(f"+ {artist}: {added} tracks added")
            else:
                warn(f"No tracks found for '{artist}' (or already in playlist)")

        for artist, removed in edits.removed_artists:
            if removed:
                info(f"- {artist}: {removed} tracks removed")
            else:
                warn(f"'{artist}' not in playlist.")

        if add_track:
            added = edits.added_tracks
            if added:
                confirm(f"+ {added} track(s) added")
            else:
                warn("No tracks added (already in playlist, FLAC, or missing).")

        if remove_track:
            removed = edits.removed_tracks
            if removed:
                info(f"- {removed} track(s) removed")
            else:
                warn("No matching tracks were in the playlist.")

        if description:
            confirm(f'Description set for "{playlist_name}"')

        final_size = actions.get_playlist_size(db, playlist_name)
        tracks = db.get_playlist(playlist_name)
        success(
            f"Playlist '{playlist_name}' — "
            f"{len(tracks)} tracks, {_fmt_size(final_size)}"
        )
        if final_size > capacity:
            warn(
                f"This is {_fmt_size(final_size - capacity)} over your iPod's capacity."
            )
        db.close()
        return

    # Interactive mode (no flags)
    import questionary

    existing = db.get_playlist(playlist_name)
    if not existing and not actions.playlist_exists(db, playlist_name):
        error(
            f"Playlist '{playlist_name}' not found. "
            "Run `clickwheel select` to create one, "
            'or use `clickwheel edit --add "Artist"` to start one.'
        )
        db.close()
        raise typer.Exit(1)

    capacity = cfg.ipod_capacity_bytes
    all_artists = actions.list_artists(db)
    playlist_artists = actions.get_playlist_artists(db, playlist_name)
    playlist_size = actions.get_playlist_size(db, playlist_name)
    current_names = {a["name"] for a in playlist_artists}

    status(f"Editing playlist: {playlist_name}")
    info(f"Current: {len(existing)} tracks, {_fmt_size(playlist_size)}")
    _print_capacity_bar(playlist_size, capacity)
    info("")

    while True:
        action = questionary.select(
            "What would you like to do?",
            choices=[
                "Add artists",
                "Remove artists",
                "Add songs",
                "Remove songs",
                "Show current playlist",
                "Done",
            ],
        ).ask()

        if action is None or action == "Done":
            break

        if action == "Show current playlist":
            playlist_artists = actions.get_playlist_artists(db, playlist_name)
            if playlist_artists:
                t = table(title="Artists in playlist")
                t.add_column("Artist")
                t.add_column("Tracks", justify="right")
                t.add_column("Size", justify="right")
                for a in playlist_artists:
                    size = _fmt_size(a["total_bytes"] or 0)
                    t.add_row(a["name"], str(a["tracks"]), size)
                print_table(t)
            else:
                warn("Playlist is empty.")
            continue

        if action == "Add artists":
            available = [a for a in all_artists if a["name"] not in current_names]
            if not available:
                warn("All artists are already in the playlist.")
                continue
            choices = [
                questionary.Choice(
                    title=(
                        f"{a['name']}  "
                        f"({a['tracks']} tracks, "
                        f"{_fmt_size(a['total_bytes'] or 0)})"
                    ),
                    value=a["name"],
                )
                for a in available
            ]
            to_add = questionary.checkbox(
                "Select artists to add (space to toggle, enter to confirm):",
                choices=choices,
            ).ask()
            if to_add:
                for name in to_add:
                    added = actions.add_artist_to_playlist(db, playlist_name, name)
                    current_names.add(name)
                    confirm(f"+ {name}: {added} tracks added")

        if action == "Remove artists":
            playlist_artists = actions.get_playlist_artists(db, playlist_name)
            if not playlist_artists:
                warn("Playlist is empty.")
                continue
            choices = [
                questionary.Choice(
                    title=f"{a['name']}  ({a['tracks']} tracks)",
                    value=a["name"],
                )
                for a in playlist_artists
            ]
            to_remove = questionary.checkbox(
                "Select artists to remove (space to toggle, enter to confirm):",
                choices=choices,
            ).ask()
            if to_remove:
                for name in to_remove:
                    removed = actions.remove_artist_from_playlist(
                        db, playlist_name, name
                    )
                    current_names.discard(name)
                    info(f"Removed {name} ({removed} tracks)")

        if action == "Add songs":
            query = questionary.text(
                "Search for songs to add (artist, album, or title):"
            ).ask()
            if not query:
                continue
            results = actions.search_tracks(db, query, limit=100)
            in_playlist = {t["path"] for t in db.get_playlist(playlist_name)}
            available = [t for t in results if t["path"] not in in_playlist]
            if not available:
                warn("No matching songs found (or all already in the playlist).")
                continue
            choices = [
                questionary.Choice(
                    title=(
                        f"{t['artist']} — {t['title']}  "
                        f"({t['album']}, {_fmt_size(t['file_size'] or 0)})"
                    ),
                    value=t["path"],
                )
                for t in available
            ]
            to_add = questionary.checkbox(
                "Select songs to add (space to toggle, enter to confirm):",
                choices=choices,
            ).ask()
            if to_add:
                added = actions.add_tracks_to_playlist(db, playlist_name, to_add)
                current_names = {
                    a["name"] for a in actions.get_playlist_artists(db, playlist_name)
                }
                confirm(f"+ {added} song(s) added")

        if action == "Remove songs":
            tracks = db.get_playlist(playlist_name)
            if not tracks:
                warn("Playlist is empty.")
                continue
            choices = [
                questionary.Choice(
                    title=f"{t['artist']} — {t['title']}  ({t['album']})",
                    value=t["path"],
                )
                for t in tracks
            ]
            to_remove = questionary.checkbox(
                "Select songs to remove (space to toggle, enter to confirm):",
                choices=choices,
            ).ask()
            if to_remove:
                removed = actions.remove_tracks_from_playlist(
                    db, playlist_name, to_remove
                )
                current_names = {
                    a["name"] for a in actions.get_playlist_artists(db, playlist_name)
                }
                info(f"Removed {removed} song(s)")

        playlist_size = actions.get_playlist_size(db, playlist_name)
        _print_capacity_bar(playlist_size, capacity)

        if playlist_size > capacity:
            over = playlist_size - capacity
            warn(f"Over capacity by {_fmt_size(over)}.")

    final_size = actions.get_playlist_size(db, playlist_name)
    tracks = db.get_playlist(playlist_name)
    success(
        f"Playlist '{playlist_name}' saved — "
        f"{len(tracks)} tracks, {_fmt_size(final_size)}"
    )
    if final_size > capacity:
        warn(f"This is {_fmt_size(final_size - capacity)} over your iPod's capacity.")
    db.close()


@app.command(rich_help_panel="iPod")
def diff(
    playlist_name: str = typer.Argument("ipod", help="Playlist to diff against iPod"),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Preview changes before syncing to your iPod."""
    _check_macos()
    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    try:
        d = actions.compute_diff(cfg, db, playlist_name)
    except actions.ClickwheelError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    summary = (
        f"{len(d.to_add)} to add, "
        f"{len(d.to_remove)} kept outside this playlist, "
        f"{len(d.unchanged)} already on iPod"
    )
    print_panel(summary, title=f"Diff: {playlist_name}", style="cyan")

    if d.to_add:
        info("")
        add_table = table(title="[green]+ To Add[/green]")
        add_table.add_column("Artist")
        add_table.add_column("Album")
        add_table.add_column("Title")
        for artist, album, title in d.to_add_display():
            add_table.add_row(artist, album, title)
        print_table(add_table)

    if d.to_remove:
        info("")
        rm_table = table(title="Kept on iPod")
        rm_table.add_column("Artist")
        rm_table.add_column("Album")
        rm_table.add_column("Title")
        for artist, album, title in d.to_remove:
            rm_table.add_row(artist, album, title)
        print_table(rm_table)

    if d.artwork_sources:
        info(f"Missing artwork on {len(d.artwork_sources)} tracks with local covers.")
    if not d.device_playlist_matches:
        verb = "Replace" if d.device_playlist_ids is not None else "Create"
        info(f"{verb} playlist '{playlist_name}' on the iPod.")
    elif not d.artwork_sources:
        confirm("Your iPod matches this playlist.")

    db.close()


@app.command(rich_help_panel="iPod")
def sync(
    playlist_name: str = typer.Argument("ipod", help="Playlist to sync"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would change without doing it"
    ),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan"
    ),
) -> None:
    """Send your playlist to the iPod."""
    _check_macos()
    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    try:
        d = actions.compute_diff(cfg, db, playlist_name)
    except actions.ClickwheelError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    # Use the approved rows, including the missing flags read in that snapshot.
    blocking = [t for t in d.to_add if t.get("missing_since")]
    if blocking:
        error(
            f"{len(blocking)} track(s) in '{playlist_name}' reference "
            "files that no longer exist on disk."
        )
        warn(f"Run `clickwheel heal {playlist_name}` to drop the dead references.")
        db.close()
        raise typer.Exit(1)

    status(f"Syncing playlist '{playlist_name}' to iPod")
    info(
        f"  {len(d.to_add)} to add ({_fmt_size(d.add_size_bytes)}), "
        f"{len(d.to_remove)} outside the playlist will be kept"
    )

    if d.artwork_sources:
        info(f"  Fill missing artwork for {len(d.artwork_sources)} tracks")
    replace = not d.device_playlist_matches and d.device_playlist_ids is not None
    if not d.device_playlist_matches:
        verb = "Replace" if replace else "Create"
        info(f"  {verb} playlist '{playlist_name}' on the iPod")

    if dry_run:
        warn("Dry run — nothing was changed.")
        db.close()
        return

    if d.device_playlist_matches and not d.to_add and not d.artwork_sources:
        confirm("Your iPod is up to date.")
        db.close()
        return

    prompt = "Replace the existing iPod playlist?" if replace else "Proceed with sync?"
    if not typer.confirm(prompt, default=not replace):
        info("Cancelled.")
        db.close()
        return

    if not d.to_add and d.artwork_sources and d.device_playlist_matches:
        try:
            with spinner("Updating iPod artwork"):
                updated = actions.backfill_ipod_artwork(cfg, d)
        except (LibraryNotFoundError, IpodNotFoundError) as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        finally:
            db.close()
        if not updated:
            error("Could not update iPod artwork.")
            raise typer.Exit(1)
        success("iPod artwork updated.")
        return

    info("")
    sync_table = table(title="Syncing to iPod")
    sync_table.add_column("#", style="dim", width=6)
    sync_table.add_column("Artist")
    sync_table.add_column("Title")
    sync_table.add_column("Size", justify="right")
    sync_table.add_column("Status", justify="right")

    try:
        with live_table() as live:
            live.update(sync_table)

            def _on_event(event: SyncEvent) -> None:
                size = _fmt_size(event.track["file_size"] or 0)
                sync_table.add_row(
                    f"{event.current}/{event.total}",
                    event.track["artist"] or "?",
                    event.track["title"] or "?",
                    size,
                    "[green]OK[/green]" if event.ok else "Failed",
                )
                live.update(sync_table)

            result = actions.sync_playlist(
                cfg,
                db,
                playlist_name,
                diff=d,
                on_event=_on_event,
                on_conflict="replace" if replace else None,
            )
    except actions.ClickwheelError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    if result.copied:
        info(f"Copied {len(result.copied)} tracks to iPod.")
    if result.failed:
        warn(f"{len(result.failed)} tracks couldn't be copied:")
        groups: dict[tuple[str, str], int] = {}
        for t in result.failed:
            key = (t.get("artist") or "Unknown", t.get("album") or "Unknown")
            groups[key] = groups.get(key, 0) + 1
        for (artist, album), count in sorted(groups.items()):
            dim(f"  {artist} — {album} ({count} tracks)")

    if result.failed:
        warn("The device playlist was left unchanged.")
    if result.library_updated:
        success("iPod library updated.")
    elif result.copied or result.playlist_specs:
        warn("Could not update the iPod library.")
        if typer.confirm("Retry updating the iPod library?", default=True):
            with spinner("Retrying iPod library update"):
                result.library_updated = actions.retry_ipod_db_write(cfg, result)
            if result.library_updated:
                success("iPod library updated on retry.")
            else:
                error("Still couldn't update the iPod library.")

    if result.kept_in_place_count:
        warn(
            f"{result.kept_in_place_count} tracks on iPod aren't in this playlist. "
            "Run `clickwheel diff` to see them."
        )

    db.close()
    if result.failed or not result.library_updated:
        raise typer.Exit(1)


@app.command(name="sync-plex", rich_help_panel="Plex")
def sync_plex(
    playlist_name: str = typer.Argument(
        None,
        help="Playlist to push to Plex. Omit with --all to push every playlist.",
    ),
    all_playlists: bool = typer.Option(
        False, "--all", help="Push every clickwheel playlist to Plex."
    ),
    no_scan: bool = typer.Option(
        False, "--no-scan", help="Skip automatic library scan."
    ),
) -> None:
    """Push playlist(s) to your Plex music library."""
    if not all_playlists and not playlist_name:
        error("Specify a playlist name or pass --all.")
        raise typer.Exit(1)
    if all_playlists and playlist_name:
        error("Pass --all OR a playlist name, not both.")
        raise typer.Exit(1)

    cfg = load_config()
    db = Database(cfg.db_path)
    if not no_scan:
        maybe_auto_scan(cfg, db)

    if all_playlists:
        targets = [p["name"] for p in actions.list_playlists(db)]
        if not targets:
            warn("No clickwheel playlists to push.")
            db.close()
            return
    else:
        targets = [playlist_name]

    failed = False
    for target in targets:
        status(f"Pushing '{target}' to Plex")
        try:
            with spinner(f"Uploading '{target}' to Plex"):
                result = actions.sync_playlist_to_plex(cfg, db, target)
        except PlexExtraNotInstalledError as exc:
            error(str(exc))
            db.close()
            raise typer.Exit(1) from exc
        except (
            PlexNotConfiguredError,
            PlexUnreachableError,
            PlexSectionNotFoundError,
            PlexPathRemapError,
            PlaylistNotFoundError,
        ) as exc:
            error(str(exc))
            if not all_playlists:
                db.close()
                raise typer.Exit(1) from exc
            failed = True
            continue

        unresolved = result.pushed - result.resolved
        (warn if unresolved > 0 else success)(
            f"  '{target}' -> Plex: {result.resolved}/{result.pushed} tracks resolved"
        )
        if unresolved > 0:
            failed = True
            warn(
                f"  {unresolved} track(s) weren't found in Plex's index. "
                "They may not be scanned into Plex yet."
            )
        dim(f"  M3U: {result.m3u_local_path}")

    db.close()
    if failed:
        raise typer.Exit(1)


plex_app = typer.Typer(
    name="plex",
    help="Plex integration commands.",
    no_args_is_help=True,
)
app.add_typer(plex_app, name="plex", rich_help_panel="Plex")


@plex_app.command(name="doctor")
def plex_doctor_cmd() -> None:
    """Probe your Plex config end-to-end. Reports each stage (config,
    plexapi install, server connect, music section lookup, sample-track
    resolution) so failures point at exactly what's broken."""
    cfg = load_config()
    db = Database(cfg.db_path)
    try:
        result = actions.plex_doctor(cfg, db)
    finally:
        db.close()

    status("Plex doctor")
    for stage in result.stages:
        prefix = f"  {stage.name}:"
        if stage.ok:
            success(f"{prefix} {stage.detail}")
        else:
            error(f"{prefix} {stage.detail}")

    if not result.ok:
        raise typer.Exit(1)
    info("")
    dim("All checks passed. Try: clickwheel sync-plex <playlist>")


@plex_app.command(name="list")
def plex_list_cmd() -> None:
    """List every audio playlist on your Plex server, with kind and size."""
    cfg = load_config()
    try:
        with spinner("Reading Plex playlists..."):
            playlists = actions.list_plex_playlists(cfg)
    except PlexExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (PlexNotConfiguredError, PlexUnreachableError) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    if not playlists:
        warn("No audio playlists on Plex.")
        return

    t = table(title="Plex audio playlists")
    t.add_column("Name")
    t.add_column("Kind")
    t.add_column("Tracks", justify="right")
    for pl in sorted(playlists, key=lambda p: (p.smart, p.name.lower())):
        kind_style = "[dim]smart[/dim]" if pl.smart else "[green]manual[/green]"
        t.add_row(pl.name, kind_style, f"{pl.track_count:,}")
    print_table(t)


@plex_app.command(name="pull")
def plex_pull_cmd(
    name: str = typer.Argument(..., help="Plex playlist to pull into clickwheel."),
    include_smart: bool = typer.Option(
        False,
        "--include-smart",
        help="Allow pulling a smart playlist (freezes a snapshot).",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Replace an existing clickwheel playlist with the same name.",
    ),
) -> None:
    """Pull a playlist from Plex back into clickwheel's local store.

    For recovering hand-curated playlists after a clean install (Plex keeps
    them server-side; clickwheel's catalog didn't). Tracks are matched against
    your library; unmatched ones are reported so you can chase them.
    """
    cfg = load_config()
    db = Database(cfg.db_path)
    try:
        with spinner(f"Pulling '{name}' from Plex..."):
            result = actions.pull_playlist_from_plex(
                cfg,
                db,
                name,
                include_smart=include_smart,
                overwrite=overwrite,
            )
    except PlexExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (
        PlexNotConfiguredError,
        PlexUnreachableError,
        PlexPlaylistNotFoundError,
        PlexSmartPlaylistError,
        PlaylistAlreadyExistsError,
    ) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        db.close()

    verb = "Replaced" if result.replaced else "Created"
    success(
        f"{verb} '{result.playlist_name}': "
        f"{result.matched}/{result.total_plex_tracks} tracks matched"
    )
    if result.description:
        dim(f"  Description: {result.description}")
    if result.skipped_no_path:
        warn(
            f"  {result.skipped_no_path} track(s) on Plex had no resolvable file "
            "path and were skipped."
        )
    if result.unmatched:
        warn(
            f"  {result.unmatched} track(s) on Plex didn't match clickwheel's "
            "index. Run `clickwheel scan` if the library has changed."
        )
        unmatched_table = table(title="Unmatched")
        unmatched_table.add_column("Artist")
        unmatched_table.add_column("Title")
        unmatched_table.add_column("Why", style="dim")
        for u in result.unmatched_details[:20]:
            unmatched_table.add_row(
                u.get("artist", "") or "?",
                u.get("title", "") or "?",
                u.get("reason", "") or "?",
            )
        print_table(unmatched_table)
        if len(result.unmatched_details) > 20:
            dim(f"  ... and {len(result.unmatched_details) - 20} more.")


@app.command(rich_help_panel="iPod")
def ls() -> None:
    """Show what's on your iPod."""
    _check_macos()
    cfg = load_config()
    try:
        contents = actions.read_ipod_contents(cfg)
    except IpodNotFoundError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    tracks = contents["tracks"]
    if not tracks:
        warn("Your iPod is empty.")
        return

    artists: dict[str, list[dict]] = {}
    total_size = 0
    for t in tracks:
        name = t.get("artist", "Unknown")
        artists.setdefault(name, []).append(t)
        total_size += t.get("size", 0)

    t = table(title="iPod Contents")
    t.add_column("Artist")
    t.add_column("Tracks", justify="right")
    t.add_column("Albums", justify="right")

    for name in sorted(artists, key=str.lower):
        artist_tracks = artists[name]
        albums = {tr.get("album", "") for tr in artist_tracks}
        t.add_row(name, str(len(artist_tracks)), str(len(albums)))

    print_table(t)
    status(f"\n{len(tracks)} tracks, {len(artists)} artists, {_fmt_size(total_size)}")


@app.command(rich_help_panel="iPod")
def eject() -> None:
    """Safely disconnect the iPod."""
    _check_macos()
    cfg = load_config()
    try:
        with spinner("Ejecting iPod..."):
            actions.eject_ipod(cfg)
    except IpodNotFoundError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except EjectFailedError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    confirm("iPod ejected. Safe to unplug.")


@app.command(rich_help_panel="Last.fm")
def scrobble(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show plays without submitting"
    ),
    show_status: bool = typer.Option(
        False, "--status", help="Show Last.fm profile info"
    ),
    auth: bool = typer.Option(
        False, "--auth", help="Authorize clickwheel with your Last.fm account"
    ),
) -> None:
    """Submit your recent iPod listens to Last.fm."""
    from clickwheel.scrobble import (
        authenticate_lastfm,
        complete_lastfm_auth,
        get_lastfm_profile,
    )

    cfg = load_config()

    if not cfg.lastfm_api_key:
        error(
            "Last.fm isn't configured. "
            "Add your API key to ~/.clickwheel/config.yaml or .env"
        )
        raise typer.Exit(1)

    if not cfg.lastfm_api_secret:
        error(
            "Last.fm API secret is missing. Add it to ~/.clickwheel/config.yaml or .env"
        )
        raise typer.Exit(1)

    if auth:
        status("Opening Last.fm in your browser...")
        info("Authorize clickwheel, then come back here.")
        url, sg = authenticate_lastfm(cfg.lastfm_api_key, cfg.lastfm_api_secret)
        info(f"  Auth URL: {url}")
        typer.prompt("Press Enter after you've approved in your browser", default="")
        try:
            session_key = complete_lastfm_auth(sg, url)
        except Exception as exc:
            error(f"Auth failed: {exc}")
            raise typer.Exit(1) from exc
        _save_session_key(cfg, session_key)
        success("Last.fm authorized! Session key saved to config.")
        return

    if show_status:
        profile = get_lastfm_profile(
            cfg.lastfm_api_key, cfg.lastfm_api_secret, cfg.lastfm_username
        )
        if profile:
            status(f"Last.fm: {profile['name']}")
            info(f"  Total scrobbles: {profile['playcount']:,}")
            info(f"  {profile['url']}")
        else:
            error("Couldn't reach Last.fm. Check your API key and internet connection.")
            raise typer.Exit(1)
        return

    if not cfg.lastfm_session_key:
        error(
            "Last.fm not authorized. "
            "Run `clickwheel scrobble --auth` to connect your account."
        )
        raise typer.Exit(1)

    db = Database(cfg.db_path)
    try:
        _scrobble_plays(cfg, db, dry_run)
    except actions.ClickwheelError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        db.close()


def _scrobble_plays(cfg: Config, db: Database, dry_run: bool) -> None:
    with spinner("Checking iPod for recent listens"):
        plays_status = actions.collect_ipod_plays(cfg, db)

    if (
        plays_status["oldest_age_days"] is not None
        and plays_status["oldest_age_days"] > 12
    ):
        warn(
            f"Some listens are {plays_status['oldest_age_days']:.0f} days old. "
            "Last.fm won't accept anything older than 14 days — sync soon."
        )

    info(
        f"Found {plays_status['plays_found']} listens on the iPod. "
        f"Added {plays_status['new_cached']} to the cache."
    )

    pending = actions.read_pending_scrobbles(db)
    if dry_run or not pending:
        _check_unconfirmed(actions.unconfirmed_scrobbles(db), dry_run=dry_run)
    if not pending:
        info("No listens ready to send.")
        return

    if dry_run:
        from datetime import datetime

        t = table(title=f"Pending Scrobbles ({len(pending)})")
        t.add_column("Time")
        t.add_column("Artist")
        t.add_column("Title")
        t.add_column("Album")
        for s in pending[:50]:
            ts = datetime.fromtimestamp(s["timestamp"]).strftime("%m/%d %H:%M")
            t.add_row(ts, s["artist"], s["title"], s.get("album") or "")
        if len(pending) > 50:
            t.add_row("", f"+ {len(pending) - 50} more", "", "")
        print_table(t)
        warn("Dry run. No listens sent.")
        return

    with spinner(f"Sending {len(pending)} listens to Last.fm"):
        result = actions.submit_pending_scrobbles(cfg, db, pending=pending)

    if result.submitted:
        success(f"Sent {result.submitted} listens to Last.fm.")
    if result.failed:
        warn(f"{result.failed} failed.")
        remaining = actions.read_pending_scrobbles(db)
        if remaining and typer.confirm("Retry failed scrobbles now?", default=True):
            with spinner(f"Retrying {len(remaining)} scrobbles"):
                result = actions.submit_pending_scrobbles(cfg, db, pending=remaining)
            if result.submitted:
                success(f"Sent {result.submitted} more on retry.")

    _check_unconfirmed(result.unconfirmed)
    if result.failed:
        error(f"{result.failed} failed. Run `clickwheel scrobble` to retry.")
        raise typer.Exit(1)


def _check_unconfirmed(count: int, *, dry_run: bool = False) -> None:
    if count:
        warn(
            f"{count} unconfirmed listens. Check your Last.fm history. "
            "Clickwheel will hold these listens to prevent duplicates."
        )
        if not dry_run:
            raise typer.Exit(1)


def _print_scan_delta(result: actions.ScanResult, full: bool) -> None:
    """Print a one-line summary of what the scan changed."""
    if full:
        info(f"Full scan complete — {result.added:,} tracks indexed.")
    elif result.added or result.updated or result.missing:
        line = f"Scan complete — {result.added:,} added, {result.updated:,} updated"
        if result.missing:
            line += f", {result.missing:,} now missing"
        line += f" ({result.unchanged:,} unchanged)."
        info(line)
    else:
        info("Scan complete — no changes; library already up to date.")


def _print_stats(stats: dict, formats: list[dict], scan_errors: int) -> None:
    """Print scan results in a formatted table."""
    total_gb = (stats["total_bytes"] or 0) / (1024 * 1024 * 1024)
    hours = (stats["total_seconds"] or 0) / 3600

    summary = table(title="Library Summary", show_header=False)
    summary.add_column("Label")
    summary.add_column("Value")
    summary.add_row("Tracks", f"{stats['total_tracks']:,}")
    summary.add_row("Artists", f"{stats['artists']:,}")
    summary.add_row("Albums", f"{stats['albums']:,}")
    summary.add_row("Total size", f"{total_gb:.1f} GB")
    summary.add_row("Total duration", f"{hours:.1f} hours")
    print_table(summary)

    info("")
    fmt_table = table(title="Formats")
    fmt_table.add_column("Format")
    fmt_table.add_column("Tracks", justify="right")
    fmt_table.add_column("Size", justify="right")
    for f in formats:
        size_gb = (f["total_bytes"] or 0) / (1024 * 1024 * 1024)
        fmt_table.add_row(f["format"].upper(), f"{f['count']:,}", f"{size_gb:.1f} GB")
    print_table(fmt_table)

    info("")
    quality = table(title="Metadata Quality")
    quality.add_column("Check")
    quality.add_column("OK", justify="right", style="green")
    quality.add_column("Missing", justify="right", style="red")

    total = stats["total_tracks"]
    quality.add_row(
        "Album art",
        str(stats["with_art"]),
        str(stats["without_art"]),
    )
    quality.add_row(
        "Genre",
        str(total - stats["missing_genre"]),
        str(stats["missing_genre"]),
    )
    quality.add_row(
        "Title",
        str(total - stats["missing_title"]),
        str(stats["missing_title"]),
    )
    quality.add_row(
        "Artist",
        str(total - stats["missing_artist"]),
        str(stats["missing_artist"]),
    )
    print_table(quality)

    if scan_errors:
        warn(f"{scan_errors} files or folders couldn't be read. Rerun the scan.")


def _print_artist_table(artists: list[dict]) -> None:
    """Print numbered table of artists."""
    t = table(title="Artists")
    t.add_column("#", style="dim", width=5)
    t.add_column("Artist")
    t.add_column("Albums", justify="right")
    t.add_column("Tracks", justify="right")
    t.add_column("Size", justify="right")

    for i, a in enumerate(artists, 1):
        size_gb = (a["total_bytes"] or 0) / (1024 * 1024 * 1024)
        t.add_row(
            str(i),
            a["name"],
            str(a["albums"]),
            str(a["tracks"]),
            f"{size_gb:.2f} GB",
        )

    print_table(t)


def _print_capacity_bar(used: int, capacity: int) -> None:
    """Print a visual capacity bar."""
    pct = (used / capacity * 100) if capacity > 0 else 0
    bar_width = 40
    filled = int(bar_width * min(pct, 100) / 100)
    bar = "#" * filled + "-" * (bar_width - filled)
    msg = f"[{bar}] {pct:.1f}% ({_fmt_size(used)} / {_fmt_size(capacity)})"
    if pct >= 80:
        warn(msg)
    else:
        confirm(msg)


def _fmt_size(size_bytes: int) -> str:
    """Format bytes as human-readable size."""
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / 1024:.1f} KB"


def _save_session_key(cfg, session_key: str) -> None:
    """Append the Last.fm session key to the config file."""
    from clickwheel.config import CONFIG_FILE

    lines = []
    replaced = False
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE) as f:
            for line in f:
                if line.strip().startswith("lastfm_session_key:"):
                    lines.append(f"lastfm_session_key: {session_key}\n")
                    replaced = True
                else:
                    lines.append(line)
    if not replaced:
        lines.append(f"lastfm_session_key: {session_key}\n")

    with open(CONFIG_FILE, "w") as f:
        f.writelines(lines)


def _get_path() -> str:
    """Get PATH with common Homebrew locations."""
    import os

    path = os.environ.get("PATH", "")
    extra = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]
    return ":".join([*extra, path])


def _run_fix(
    cfg,
    target: str,
    *,
    refresh_mb: bool = False,
    refresh_genres: bool = False,
) -> None:
    """Run the metadata cleanup pipeline.

    Three native phases — no subprocess, no beets:

    1. **Repair albumartist** (`actions.repair_albumartist`) — fixes the
       legacy Zune/WMP corruption where the album title got written
       into the `albumartist` slot. Index-driven: only opens files the
       SQLite index has flagged as broken.
    2. **Cloud artwork + release years** (`actions.apply_cloud_artwork`)
       — MusicBrainz lookup + Cover Art Archive fetch, with a
       `mb_matches` cache and a per-album skip when the index says
       everything's already complete. When Plex is configured, whatever
       MusicBrainz can't supply falls back to Plex's album art and year.
    3. **Cloud genres** (`actions.apply_cloud_genres`) — Last.fm
       top-tag lookup via pylast, with a `genre_matches` cache and a
       per-album skip when every track already has a genre.

    Both lookup steps cache positive and negative outcomes, so re-runs
    on an unchanged library do zero network work. Pass `--refresh-mb`
    or `--refresh-genres` to invalidate the respective cache.
    """
    target_path = Path(target)
    failed = 0

    db = Database(cfg.db_path)
    try:
        # Step 1: repair albumartist. Has to come first so the artwork
        # and genre steps read the corrected (artist, album) off disk
        # when grouping files into albums.
        #
        # The repair queries the SQLite index for broken files rather
        # than walking the filesystem, so the index needs to be fresh —
        # `maybe_auto_scan` handles that.
        status("Step 1/3  Repairing album artist tags")
        try:
            maybe_auto_scan(cfg, db)
            repair = actions.repair_albumartist(
                db,
                target_path,
                on_track=lambda p: dim(f"  {p.parent.name}/{p.name}"),
            )
            confirm(
                f"  Inspected {repair.scanned} candidate(s), repaired {repair.repaired}"
            )
            if repair.failed:
                failed += 1
                warn(f"  Could not repair {len(repair.failed)} file(s)")
        except Exception as exc:
            warn(f"  Repair step failed: {exc}")
            failed += 1

        # Step 2: artwork + year via MusicBrainz / Cover Art Archive.
        if refresh_mb:
            cleared = db.clear_mb_cache()
            cleared_plex = db.clear_plex_art_cache()
            dim(
                f"  Cleared {cleared} cached MusicBrainz match(es) and "
                f"{cleared_plex} Plex lookup(s)."
            )
        status("Step 2/3  Fetching album art and dates from MusicBrainz")
        try:
            art = actions.apply_cloud_artwork(
                db,
                target_path,
                refresh=refresh_mb,
                on_album=lambda a: dim(f"  {a}"),
                cfg=cfg,
            )
            confirm(
                f"  {art.albums_matched}/{art.albums_seen} albums matched "
                f"— art on {art.art_embedded} tracks, "
                f"years on {art.years_set}"
            )
            dim(
                f"  Skipped {art.albums_skipped_complete} already-complete "
                f"album(s) · {art.cache_hits} cache hit(s), "
                f"{art.cache_misses} MB lookup(s)"
            )
            if art.plex_filled:
                confirm(
                    f"  Filled from Plex ({len(art.plex_filled)}): "
                    + ", ".join(art.plex_filled)
                )
            if (
                art.plex_error
                or art.plex_failed
                or art.lookup_failed
                or art.art_fetch_failed
                or art.write_failed
            ):
                failed += 1
            if art.plex_error:
                warn(f"  Plex fallback skipped: {art.plex_error}")
            if art.plex_failed:
                warn(
                    f"  Plex lookup failed for {len(art.plex_failed)} album(s), "
                    "e.g. " + art.plex_failed[0]
                )
            if art.lookup_failed:
                warn(
                    f"MusicBrainz lookup failed for {len(art.lookup_failed)} album(s)."
                    " Rerun fix to retry."
                )
            if art.unmatched:
                warn("  No MusicBrainz match: " + ", ".join(art.unmatched))
            if art.art_fetch_failed:
                warn(
                    "  Cover Art Archive unreachable — rerun `fix` to retry: "
                    + ", ".join(art.art_fetch_failed)
                )
            if art.write_failed:
                warn(
                    f"  Couldn't write {len(art.write_failed)} file(s) "
                    "(check permissions), e.g. " + art.write_failed[0]
                )
        except Exception as exc:
            warn(f"  Artwork step failed: {exc}")
            failed += 1

        # Step 3: genres via Last.fm.
        if refresh_genres:
            cleared = db.clear_genre_cache()
            dim(f"  Cleared {cleared} cached genre match(es).")
        status("Step 3/3  Fetching genres from Last.fm")
        try:
            genres = actions.apply_cloud_genres(
                db,
                target_path,
                api_key=cfg.lastfm_api_key,
                refresh=refresh_genres,
                on_album=lambda a: dim(f"  {a}"),
            )
            if genres.skipped_no_credentials:
                warn(
                    "  Last.fm not configured — skipping genres. "
                    "Set LASTFM_API_KEY or run `clickwheel scrobble --auth`."
                )
            else:
                confirm(
                    f"  {genres.albums_matched}/{genres.albums_seen} albums "
                    f"tagged — genres on {genres.tracks_tagged} track(s)"
                )
                dim(
                    f"  Skipped {genres.albums_skipped_complete} already-tagged "
                    f"album(s) · {genres.cache_hits} cache hit(s), "
                    f"{genres.cache_misses} Last.fm lookup(s)"
                )
                if genres.lookup_failed:
                    warn(
                        f"Last.fm failed for {len(genres.lookup_failed)} album(s)."
                        " Rerun fix to retry."
                    )
                if genres.write_failed:
                    warn(
                        f"Genre writes failed for {len(genres.write_failed)} file(s), "
                        f"including {genres.write_failed[0]}."
                    )
                if genres.lookup_failed or genres.write_failed:
                    failed += 1
                if genres.unmatched:
                    warn("  No Last.fm tags: " + ", ".join(genres.unmatched))
        except Exception as exc:
            warn(f"  Genre step failed: {exc}")
            failed += 1
    finally:
        db.close()

    if failed == 0:
        success("Metadata cleanup complete.")
    else:
        error(f"Metadata cleanup finished with errors in {failed} of 3 steps.")
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# Apple Music subcommand group
# ---------------------------------------------------------------------------


apple_app = typer.Typer(
    name="apple",
    help="Apple Music integration commands.",
    no_args_is_help=True,
)
app.add_typer(apple_app, name="apple", rich_help_panel="Apple Music")


@apple_app.command(name="auth")
def apple_auth_cmd() -> None:
    """Run the Music User Token authorization flow.

    Opens your browser to sign in with your Apple ID, then saves the token to
    `~/.clickwheel/.env`. One-time per Mac and Apple ID; the token is long-lived
    but can be revoked.
    """
    cfg = load_config()
    status("Apple Music auth")
    info("  Opening your browser to a local auth page...")
    info("  Click 'Authorize with Apple Music', sign in, then return here.")
    try:
        with spinner("Waiting for browser authorization..."):
            token = actions.apple_music_auth(cfg)
    except AppleMusicExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicAuthError,
        AppleMusicUnreachableError,
    ) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    success(f"Authorized. User token saved ({len(token)} chars).")
    dim("Try: clickwheel apple doctor")


@apple_app.command(name="doctor")
def apple_doctor_cmd() -> None:
    """Probe Apple Music end-to-end (config, .p8, dev token, user token,
    storefront, iCloud Music Library state). Mirrors `plex doctor`.
    """
    cfg = load_config()
    try:
        result = actions.apple_music_doctor(cfg)
    except Exception as exc:
        error(f"Apple Music doctor crashed: {exc}")
        raise typer.Exit(1) from exc

    status("Apple Music doctor")
    for stage in result.stages:
        prefix = f"  {stage.name}:"
        if stage.ok:
            success(f"{prefix} {stage.detail}")
        else:
            error(f"{prefix} {stage.detail}")

    if not result.ok:
        raise typer.Exit(1)
    info("")
    dim("All checks passed. Try: clickwheel apple match <playlist>")


@apple_app.command(name="match")
def apple_match_cmd(
    name: str = typer.Argument(..., help="clickwheel playlist to match."),
    refresh: bool = typer.Option(
        False, "--refresh", help="Ignore the cache and re-match every track."
    ),
    min_confidence: float = typer.Option(
        0.85, "--min-confidence", help="Threshold between matched and low-confidence."
    ),
) -> None:
    """Preview how a playlist's tracks resolve to Apple Music song IDs.

    Read-only (creates nothing), but caches the matches so the next `apple push`
    is faster. Tracks below `--min-confidence` are flagged low-confidence for
    review before pushing.
    """
    cfg = load_config()
    db = Database(cfg.db_path)
    try:
        with spinner(f"Matching '{name}' against Apple Music..."):
            result = actions.match_playlist_to_apple_music(
                cfg, db, name, refresh=refresh, min_confidence=min_confidence
            )
    except AppleMusicExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicUnreachableError,
        PlaylistNotFoundError,
    ) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        db.close()

    status(f"Match preview for '{name}'")
    info(
        f"  storefront={result.storefront}  iCloud Music Library="
        f"{'ON' if result.icml else 'OFF'}"
    )
    success(f"  matched ({result.matched}/{result.total})")
    if result.low_confidence:
        warn(f"  low confidence ({result.low_confidence})")
    if result.unmatched:
        warn(f"  unmatched ({result.unmatched})")
    info("")

    t = table(title="Tracks")
    t.add_column("Status", width=10)
    t.add_column("Artist")
    t.add_column("Title")
    t.add_column("Conf", justify="right")
    t.add_column("Why", style="dim")
    for row in result.tracks[:50]:
        if row.song_id is None:
            statuslbl = "[red]miss[/red]"
        elif row.confidence >= min_confidence:
            statuslbl = "[green]ok[/green]"
        else:
            statuslbl = "[yellow]low[/yellow]"
        t.add_row(
            statuslbl,
            row.artist or "?",
            row.title or "?",
            f"{row.confidence:.2f}" if row.song_id else "—",
            row.reason,
        )
    print_table(t)
    if len(result.tracks) > 50:
        dim(f"  ... and {len(result.tracks) - 50} more rows.")


@apple_app.command(name="push")
def apple_push_cmd(
    name: str = typer.Argument(..., help="clickwheel playlist to push to Apple Music."),
    refresh: bool = typer.Option(
        False, "--refresh", help="Ignore the cache and re-match every track."
    ),
    min_confidence: float = typer.Option(
        0.85, "--min-confidence", help="Reject matches below this confidence."
    ),
    include_low: bool = typer.Option(
        False,
        "--include-low",
        help="Push low-confidence matches too (use after reviewing).",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation prompt."
    ),
) -> None:
    """Create a playlist in your Apple Music account from a clickwheel playlist.

    Low-confidence matches are skipped by default; pass `--include-low` (after a
    `clickwheel apple match` review) to include them.
    """
    cfg = load_config()
    db = Database(cfg.db_path)
    try:
        with spinner(f"Matching '{name}'..."):
            preview = actions.match_playlist_to_apple_music(
                cfg, db, name, refresh=refresh, min_confidence=min_confidence
            )
    except AppleMusicExtraNotInstalledError as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicUnreachableError,
        PlaylistNotFoundError,
    ) as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc

    will_push = preview.matched + (preview.low_confidence if include_low else 0)
    status(f"About to push '{name}' to Apple Music")
    info(
        f"  matched={preview.matched}  low_confidence="
        f"{preview.low_confidence}  unmatched={preview.unmatched}"
    )
    info(f"  pushing {will_push}/{preview.total} tracks")
    if not will_push:
        error("No tracks matched the selected confidence threshold.")
        if preview.low_confidence:
            dim("Review the low-confidence matches before using --include-low.")
        db.close()
        raise typer.Exit(1)
    if not yes and not typer.confirm("Proceed?", default=True):
        db.close()
        raise typer.Exit(0)

    try:
        with spinner("Creating Apple Music playlist"):
            result = actions.sync_playlist_to_apple_music(
                cfg,
                db,
                name,
                preview=preview,
                min_confidence=min_confidence,
                include_low_confidence=include_low,
            )
    except AppleMusicNoMatchesError as exc:
        error(str(exc))
        if exc.matched_low_confidence > 0:
            dim(
                "  Re-run with `--include-low` to push the low-confidence "
                "candidates anyway, or `clickwheel apple match` to inspect."
            )
        db.close()
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicUnreachableError,
        PlaylistNotFoundError,
    ) as exc:
        error(str(exc))
        db.close()
        raise typer.Exit(1) from exc
    finally:
        db.close()

    success(
        f"Pushed '{result.playlist_name}' to Apple Music — "
        f"{result.pushed} tracks (id {result.apple_music_playlist_id})"
    )
    if result.unmatched:
        warn(
            f"  {result.unmatched} track(s) had no Apple Music match. "
            "Check `clickwheel apple match` output."
        )
    if result.low_confidence_skipped:
        dim(
            f"  Skipped {result.low_confidence_skipped} low-confidence row(s). "
            "Re-run with `--include-low` to include them."
        )


@apple_app.command(name="list")
def apple_list_cmd() -> None:
    """List every library playlist in your Apple Music account.

    Read-only. Use before `apple pull` to find the playlist you want.
    Manual and smart playlists both appear; smart ones come back with
    `canEdit=false` (we can pull them but you can't push back).
    """
    cfg = load_config()
    try:
        with spinner("Reading Apple Music playlists..."):
            playlists = actions.list_apple_music_playlists(cfg)
    except AppleMusicExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicUnreachableError,
    ) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    if not playlists:
        warn("No library playlists on Apple Music.")
        return
    t = table(title="Apple Music library playlists")
    t.add_column("Name")
    t.add_column("Tracks", justify="right")
    t.add_column("Editable", width=8)
    t.add_column("ID", style="dim")
    for p in sorted(playlists, key=lambda x: x.name.lower()):
        # Apple's listing endpoint doesn't include trackCount; render
        # None as `?` rather than misleading `0`.
        tracks = f"{p.track_count:,}" if p.track_count is not None else "?"
        t.add_row(p.name, tracks, "yes" if p.can_edit else "no", p.playlist_id)
    print_table(t)


@apple_app.command(name="pull")
def apple_pull_cmd(
    name: str = typer.Argument(..., help="Apple Music playlist to import."),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Replace an existing clickwheel playlist with the same name.",
    ),
    min_fuzzy_confidence: float = typer.Option(
        0.85, "--min-fuzzy", help="Fuzzy-match threshold for unmatched cache entries."
    ),
) -> None:
    """Import an Apple Music library playlist into clickwheel's local store.

    Tracks are matched against your library; unmatched rows are reported
    (usually files Apple has that clickwheel hasn't scanned yet).
    """
    cfg = load_config()
    db = Database(cfg.db_path)
    try:
        with spinner(f"Pulling '{name}' from Apple Music..."):
            result = actions.pull_playlist_from_apple_music(
                cfg,
                db,
                name,
                overwrite=overwrite,
                min_fuzzy_confidence=min_fuzzy_confidence,
            )
    except AppleMusicExtraNotInstalledError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    except (
        AppleMusicNotConfiguredError,
        AppleMusicKeyFileError,
        AppleMusicUnreachableError,
        AppleMusicPlaylistNotFoundError,
        PlaylistAlreadyExistsError,
    ) as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        db.close()

    verb = "Replaced" if result.replaced else "Created"
    success(
        f"{verb} '{result.playlist_name}': "
        f"{result.matched}/{result.total} tracks matched locally"
    )
    if result.description:
        dim(f"  Description: {result.description}")
    if result.unmatched:
        warn(
            f"  {result.unmatched} track(s) on Apple Music had no local match. "
            "Run `clickwheel scan` if your library has changed, or accept the gap."
        )
        t = table(title="Unmatched")
        t.add_column("Artist")
        t.add_column("Title")
        t.add_column("Album", style="dim")
        unmatched_rows = [r for r in result.tracks if r.local_path is None]
        for r in unmatched_rows[:20]:
            t.add_row(r.artist or "?", r.title or "?", r.album or "?")
        print_table(t)
        if len(unmatched_rows) > 20:
            dim(f"  ... and {len(unmatched_rows) - 20} more.")


@apple_app.command(name="delete")
def apple_delete_cmd(
    name: str = typer.Argument(
        ..., help="Apple Music library playlist name to delete."
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation prompt."
    ),
) -> None:
    """Delete a library playlist from your Apple Music account.

    macOS-only; the deletion syncs to your other devices via iCloud Music
    Library. Deletes EVERY playlist matching the name, useful for clearing
    duplicates from failed pushes.
    """
    _check_macos()
    status(f"About to delete '{name}' from Apple Music via Music.app")
    info("  This drives Music.app and propagates via iCloud Music Library.")
    if not yes and not typer.confirm("Proceed?", default=False):
        raise typer.Exit(0)

    try:
        with spinner("Deleting via AppleScript..."):
            result = actions.delete_apple_music_playlist(name)
    except AppleMusicAppleScriptError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    if result.deleted == 0:
        warn(
            f"No Music.app playlist named '{name}' found. "
            "It may have already been deleted, or the name is misspelled."
        )
        raise typer.Exit(1)
    success(
        f"Deleted {result.deleted} playlist(s) named '{name}'. "
        "iCloud Music Library will propagate to your other devices."
    )
