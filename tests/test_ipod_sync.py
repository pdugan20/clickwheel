"""Regression tests for the iPod sync layer.

The big one is `test_write_ipod_db_preserves_existing_tracks` — guards
against the Phase 5 bug where `write_ipod_db` orphaned every previously-
synced track because `write_itunesdb` is "replace everything" semantics
and we passed only the newly-copied tracks. Discovered when a Weezer
test sync silently nuked 335 Taylor-Swift tracks from the iTunesDB.

If anyone ever changes `write_ipod_db` to skip merging by default again,
this test screams.
"""

from __future__ import annotations

import errno
import shutil
from pathlib import Path

import pytest

from clickwheel.ipod import sync as sync_module


def test_existing_track_to_trackinfo_round_trips_state(monkeypatch):
    """Helper preserves play counts, dates, dbid — fields users care about."""
    src = {
        "title": "My Name Is Jonas",
        "location": ":iPod_Control:Music:F00/01.m4a",
        "size": 5_000_000,
        "length": 200_000,
        "filetype": "m4a",
        "bitrate": 256,
        "sampleRate": 44100,
        "artist": "Weezer",
        "album": "Weezer (Blue Album)",
        "album_artist": "Weezer",
        "genre": "Rock",
        "year": 1994,
        "trackNumber": 1,
        "totalTracks": 10,
        "discNumber": 1,
        "totalDiscs": 1,
        "playCount": 7,
        "lastPlayed": 1700000000,
        "rating": 80,
        "dateAdded": 1690000000,
        "dbid": 0x12345678ABCDEF00,
        "trackID": 42,
        "mhiiLink": 0x999,
        "artworkCount": 1,
        "artworkSize": 50000,
    }
    ti = sync_module._existing_track_to_trackinfo(src)
    assert ti.title == "My Name Is Jonas"
    assert ti.location == ":iPod_Control:Music:F00/01.m4a"
    assert ti.play_count == 7  # state preserved
    assert ti.last_played == 1700000000
    assert ti.rating == 80
    assert ti.date_added == 1690000000
    assert ti.dbid == 0x12345678ABCDEF00
    assert ti.track_id == 42
    assert ti.artist == "Weezer"
    assert ti.year == 1994
    assert ti.track_number == 1
    assert ti.total_tracks == 10
    # Artwork fields must round-trip — without them, the next
    # merged-write nukes existing tracks' album art via the ArtworkDB
    # preserve-existing path missing its lookup key.
    assert ti.mhii_link == 0x999
    assert ti.artwork_count == 1
    assert ti.artwork_size == 50000


def test_write_ipod_db_preserves_existing_tracks(tmp_path, monkeypatch):
    """REGRESSION: write_ipod_db must merge new tracks with existing ones,
    not clobber. Phase 5 bug: a 10-track sync orphaned 335 prior tracks
    because write_itunesdb is "replace everything" and we passed only the
    new ones.

    This test stands in for the integration scenario by mocking the
    read/write boundary and asserting the call to write_itunesdb gets
    BOTH the existing AND new tracks.
    """
    captured_calls: list[list] = []

    def fake_read_ipod(mount):
        # Two existing tracks already on the iPod.
        return {
            "mhlt": [
                {
                    "title": "Old Track 1",
                    "location": ":iPod_Control:Music:F00:old1.mp3",
                    "artist": "OldArtist",
                    "size": 1000,
                    "length": 1000,
                    "filetype": "mp3",
                    "playCount": 5,  # play count we want to preserve
                    "dbid": 0x1111,
                },
                {
                    "title": "Old Track 2",
                    "location": ":iPod_Control:Music:F00:old2.mp3",
                    "artist": "OldArtist",
                    "size": 2000,
                    "length": 2000,
                    "filetype": "mp3",
                    "dbid": 0x2222,
                },
            ]
        }

    def fake_write_itunesdb(ipod_path, tracks, **kwargs):
        captured_calls.append(list(tracks))
        return True

    monkeypatch.setattr("clickwheel.ipod.read_ipod", fake_read_ipod, raising=True)
    monkeypatch.setattr(sync_module, "write_itunesdb", fake_write_itunesdb)

    # One newly-copied track.
    new_tracks = [
        (
            {
                "path": "/music/foo.mp3",
                "title": "New Track",
                "artist": "NewArtist",
                "format": "mp3",
                "file_size": 3000,
                "duration_seconds": 3.0,
            },
            "F00/new.mp3",
        )
    ]

    ok = sync_module.write_ipod_db(tmp_path, new_tracks)
    assert ok is True

    assert len(captured_calls) == 1
    written = captured_calls[0]
    # Must have ALL THREE tracks: 2 existing + 1 new.
    assert len(written) == 3
    titles = {t.title for t in written}
    assert titles == {"New Track", "Old Track 1", "Old Track 2"}
    # Play count from the existing track must round-trip — sync isn't
    # supposed to wipe user history.
    old1 = next(t for t in written if t.title == "Old Track 1")
    assert old1.play_count == 5
    assert old1.dbid == 0x1111


def test_write_ipod_db_full_replace_skips_merge(tmp_path, monkeypatch):
    """The escape hatch: full_replace=True writes only new tracks. Used
    for deliberate wipe-and-fill, e.g. an explicit `clickwheel reset`."""
    captured_calls: list[list] = []

    def fake_read_ipod(mount):
        # Even if existing tracks are present, full_replace ignores them.
        return {
            "mhlt": [{"title": "Old", "location": ":iPod_Control:Music:F00/old.mp3"}]
        }

    def fake_write_itunesdb(ipod_path, tracks, **kwargs):
        captured_calls.append(list(tracks))
        return True

    monkeypatch.setattr("clickwheel.ipod.read_ipod", fake_read_ipod, raising=True)
    monkeypatch.setattr(sync_module, "write_itunesdb", fake_write_itunesdb)

    new_tracks = [
        (
            {
                "path": "/music/foo.mp3",
                "title": "New",
                "format": "mp3",
            },
            "F00/new.mp3",
        )
    ]

    sync_module.write_ipod_db(tmp_path, new_tracks, full_replace=True)
    assert len(captured_calls) == 1
    assert [t.title for t in captured_calls[0]] == ["New"]


def test_write_ipod_db_path_collision_new_wins(tmp_path, monkeypatch):
    """If a newly-copied track has the same iPod-relative path as an
    existing track, the new copy wins (existing entry is dropped).

    iPod track locations use a mixed format — `:iPod_Control:Music:` as
    the prefix (colons), then `F00/filename.ext` (slash for the file
    inside the bucket dir). track_to_trackinfo builds the same shape, so
    location-equality dedup works.
    """
    captured_calls: list[list] = []

    def fake_read_ipod(mount):
        return {
            "mhlt": [
                {
                    "title": "Stale Metadata",
                    # Real iPod format: colons up to F00, then slash.
                    "location": ":iPod_Control:Music:F00/duplicate.mp3",
                    "filetype": "mp3",
                }
            ]
        }

    def fake_write_itunesdb(ipod_path, tracks, **kwargs):
        captured_calls.append(list(tracks))
        return True

    monkeypatch.setattr("clickwheel.ipod.read_ipod", fake_read_ipod, raising=True)
    monkeypatch.setattr(sync_module, "write_itunesdb", fake_write_itunesdb)

    new_tracks = [
        (
            {
                "path": "/music/foo.mp3",
                "title": "Fresh Metadata",
                "format": "mp3",
            },
            "F00/duplicate.mp3",
        )
    ]
    sync_module.write_ipod_db(tmp_path, new_tracks)

    written = captured_calls[0]
    assert len(written) == 1  # not 2 — collision deduped
    assert written[0].title == "Fresh Metadata"


def test_write_ipod_db_continues_when_existing_unreadable(tmp_path, monkeypatch):
    """If reading the existing iTunesDB fails (corrupt db, share unmounted
    mid-call), still write the new tracks — degraded but doesn't crash.
    The fail-soft is intentional: a merge failure shouldn't lose the new
    tracks the user just copied."""
    captured_calls: list[list] = []

    def fake_read_ipod(mount):
        raise OSError("simulated read failure")

    def fake_write_itunesdb(ipod_path, tracks, **kwargs):
        captured_calls.append(list(tracks))
        return True

    monkeypatch.setattr("clickwheel.ipod.read_ipod", fake_read_ipod, raising=True)
    monkeypatch.setattr(sync_module, "write_itunesdb", fake_write_itunesdb)

    new_tracks = [({"path": "/x.mp3", "title": "Only", "format": "mp3"}, "F00/x.mp3")]
    ok = sync_module.write_ipod_db(tmp_path, new_tracks)
    assert ok is True
    assert len(captured_calls[0]) == 1


def test_write_ipod_db_no_tracks_at_all(tmp_path, monkeypatch):
    """No new tracks AND nothing existing → nothing to write, returns False."""
    monkeypatch.setattr(
        "clickwheel.ipod.read_ipod", lambda m: {"mhlt": []}, raising=True
    )
    called = []
    monkeypatch.setattr(
        sync_module,
        "write_itunesdb",
        lambda *a, **kw: called.append(True) or True,
    )
    ok = sync_module.write_ipod_db(tmp_path, [])
    assert ok is False
    assert not called  # didn't bother calling write_itunesdb


def _capture_write_itunesdb(monkeypatch, existing: list[dict]) -> list[dict]:
    """Stub the iPod read/write boundary. Returns the list that collects
    each write_itunesdb call's tracks and pc_file_paths."""
    calls: list[dict] = []

    def fake_write_itunesdb(ipod_path, tracks, **kwargs):
        calls.append({"tracks": list(tracks), **kwargs})
        return True

    monkeypatch.setattr(
        "clickwheel.ipod.read_ipod", lambda mount: {"mhlt": existing}, raising=True
    )
    monkeypatch.setattr(sync_module, "write_itunesdb", fake_write_itunesdb)
    return calls


def test_write_ipod_db_keys_art_paths_by_dbid(tmp_path, monkeypatch):
    """REGRESSION: the artwork step looks up each track's source file by
    dbid. Keying by track_id (still 0 for new tracks) put every new track
    on key 0, which the artwork step drops, so no artwork was ever
    generated."""
    calls = _capture_write_itunesdb(monkeypatch, existing=[])
    new_tracks = [
        (
            {"path": f"/music/A/0{i}.mp3", "title": f"T{i}", "format": "mp3"},
            f"F00/0{i}.mp3",
        )
        for i in (1, 2)
    ]

    assert sync_module.write_ipod_db(tmp_path, new_tracks) is True

    written = calls[0]["tracks"]
    paths = calls[0]["pc_file_paths"]
    assert all(t.dbid > 0 for t in written)
    assert paths == {
        next(t.dbid for t in written if t.title == "T1"): "/music/A/01.mp3",
        next(t.dbid for t in written if t.title == "T2"): "/music/A/02.mp3",
    }


def test_write_ipod_db_backfills_art_for_playlist_tracks(tmp_path, monkeypatch):
    """Tracks already on the iPod without artwork get their source file
    passed to the artwork step when their playlist is synced. Tracks that
    already have art, or aren't in the playlist, are left alone."""
    from clickwheel.actions import IpodPlaylistSpec

    def existing(title: str, dbid: int, mhii_link: int) -> dict:
        return {
            "title": title,
            "artist": "Artist",
            "album": "Album",
            "location": f":iPod_Control:Music:F00:{dbid}.mp3",
            "filetype": "mp3",
            "dbid": dbid,
            "mhiiLink": mhii_link,
        }

    calls = _capture_write_itunesdb(
        monkeypatch,
        existing=[
            existing("No Art", 0x1111, 0),
            existing("Has Art", 0x2222, 0x77),
            existing("Not In Playlist", 0x3333, 0),
        ],
    )
    spec = IpodPlaylistSpec(
        name="Mix",
        tracks=[
            {"artist": "Artist", "album": "Album", "title": t, "path": f"/music/{t}"}
            for t in ("No Art", "Has Art")
        ],
    )

    assert sync_module.write_ipod_db(tmp_path, [], playlist_specs=[spec]) is True

    assert calls[0]["pc_file_paths"] == {0x1111: "/music/No Art"}


def test_action_sync_playlist_passes_existing_through(tmp_path, monkeypatch):
    """Integration: actions.sync_playlist's call into write_ipod_db hits
    the merge path (write_ipod_db default behavior). This is the exact
    Phase 5 path; if we ever pass full_replace=True here by mistake,
    the regression returns."""
    from clickwheel import actions
    from clickwheel.actions import Diff
    from clickwheel.config import Config
    from clickwheel.db import Database

    music = tmp_path / "music"
    music.mkdir()
    cfg = Config(
        music_dir=music,
        project_dir=tmp_path,
        ipod_mount=tmp_path / "ipod",
        auto_scan=False,
    )
    (cfg.ipod_mount).mkdir()

    db = Database(cfg.db_path)
    db.save_playlist("p", [])

    # Stub the iPod-level operations so we don't need a real device.
    monkeypatch.setattr(
        actions, "compute_diff", lambda *a, **kw: Diff(playlist="p", to_add=[])
    )
    # sync_playlist now reads existing iPod playlists for conflict
    # detection — fake those out too.
    monkeypatch.setattr(actions, "require_ipod", lambda _cfg: {"fake": "db"})
    monkeypatch.setattr("clickwheel.ipod.get_ipod_playlists", lambda _db: [])
    full_replace_flags: list[bool] = []

    def fake_write_ipod_db(
        mount,
        copied,
        *,
        full_replace=False,
        playlist_specs=None,
        overwrite_playlist_names=None,
    ):
        full_replace_flags.append(full_replace)
        return True

    def fake_copy(*a, **kw):
        return ([], [])

    import shutil as _shutil

    monkeypatch.setattr(
        _shutil, "disk_usage", lambda p: type("DU", (), {"free": 10**12})()
    )
    monkeypatch.setattr("clickwheel.ipod.sync.copy_tracks_to_ipod", fake_copy)
    monkeypatch.setattr("clickwheel.ipod.sync.write_ipod_db", fake_write_ipod_db)

    actions.sync_playlist(cfg, db, "p", diff=Diff(playlist="p", to_add=[]))
    db.close()

    # The default merge behavior must be in effect — full_replace must NOT
    # be True. If anyone changes the default they'll trip this.
    assert full_replace_flags == [False]


def test_sync_playlist_with_description_unaffected(tmp_path, monkeypatch):
    """Regression: a description on the clickwheel playlist must not
    affect the iPod sync path. The iPod writer never reads the playlists
    table — it consumes IpodPlaylistSpec(name, tracks) — so a description
    column is invisible to it. Syncing a described playlist must succeed
    exactly as an undescribed one."""
    from clickwheel import actions
    from clickwheel.actions import Diff
    from clickwheel.config import Config
    from clickwheel.db import Database

    music = tmp_path / "music"
    music.mkdir()
    cfg = Config(
        music_dir=music,
        project_dir=tmp_path,
        ipod_mount=tmp_path / "ipod",
        auto_scan=False,
    )
    cfg.ipod_mount.mkdir()

    db = Database(cfg.db_path)
    db.save_playlist("p", [], description="a described playlist")

    monkeypatch.setattr(
        actions, "compute_diff", lambda *a, **kw: Diff(playlist="p", to_add=[])
    )
    monkeypatch.setattr(actions, "require_ipod", lambda _cfg: {"fake": "db"})
    monkeypatch.setattr("clickwheel.ipod.get_ipod_playlists", lambda _db: [])

    def fake_write_ipod_db(
        mount,
        copied,
        *,
        full_replace=False,
        playlist_specs=None,
        overwrite_playlist_names=None,
    ):
        return True

    import shutil as _shutil

    monkeypatch.setattr(
        _shutil, "disk_usage", lambda p: type("DU", (), {"free": 10**12})()
    )
    monkeypatch.setattr(
        "clickwheel.ipod.sync.copy_tracks_to_ipod", lambda *a, **kw: ([], [])
    )
    monkeypatch.setattr("clickwheel.ipod.sync.write_ipod_db", fake_write_ipod_db)

    result = actions.sync_playlist(cfg, db, "p", diff=Diff(playlist="p", to_add=[]))
    db.close()

    assert result.library_updated is True


def _artless_playlist(tmp_path, monkeypatch):
    from clickwheel import actions, cli
    from clickwheel.config import Config
    from clickwheel.db import Database

    cfg = Config(music_dir=tmp_path, project_dir=tmp_path, ipod_mount=tmp_path / "ipod")
    cfg.ipod_mount.mkdir()
    source = tmp_path / "track.mp3"
    source.touch()
    db = Database(cfg.db_path)
    tags = {"artist": "Artist", "album": "Album", "title": "Song"}
    db.upsert_track({**tags, "path": str(source), "format": "mp3", "has_art": 1})
    db.commit()
    db.save_playlist("p", [str(source)])
    db.close()
    track = {**tags, "dbid": 11, "trackID": 7, "mhiiLink": 0}
    device = {"mhlt": [track], "mhlp": [{"Title": "p", "items": [{"trackID": 7}]}]}
    calls = _capture_write_itunesdb(monkeypatch, [track])
    monkeypatch.setattr("clickwheel.ipod.read_ipod", lambda mount: device)
    monkeypatch.setattr(actions, "require_ipod", lambda _: device)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)
    return cfg, calls, track


def test_merge_keeps_local_artwork_sources(tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.db import Database

    cfg, calls, _ = _artless_playlist(tmp_path, monkeypatch)
    db = Database(cfg.db_path)
    try:
        local = db.get_playlist("p")[0]
        other = str(tmp_path / "coverless.mp3")
        db.upsert_track(
            {k: local[k] for k in ("artist", "album", "title")}
            | {"path": other, "has_art": 0}
        )
        db.commit()
        db.save_playlist("p", [local["path"], other])
        result = actions.sync_playlist(cfg, db, "p", on_conflict="merge")
    finally:
        db.close()
    assert result.library_updated
    assert calls[0]["pc_file_paths"] == {11: str(tmp_path / "track.mp3")}
    assert calls[0]["playlists"][0].track_ids == [11]


def test_cli_artwork_only_sync(tmp_path, monkeypatch):
    import pytest
    from typer.testing import CliRunner

    from clickwheel.cli import app

    pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    cfg, calls, track = _artless_playlist(tmp_path, monkeypatch)
    runner = CliRunner()
    args = ["sync", "p", "--no-scan"]
    preview = runner.invoke(app, [*args, "--dry-run"])
    assert preview.exit_code == 0
    assert "artwork" in preview.output.lower()
    assert runner.invoke(app, args, input="n\n").exit_code == 0
    assert not calls
    result = runner.invoke(app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert calls[0]["pc_file_paths"] == {11: str(tmp_path / "track.mp3")}
    assert calls[0]["playlists"][0].track_ids == [11]
    assert not (cfg.ipod_mount / "iPod_Control" / "Music").exists()
    track["mhiiLink"] = 100
    assert "up to date" in runner.invoke(app, args).output
    assert len(calls) == 1

    # Tracks outside the playlist are kept, so they need no copy operation.
    track["mhiiLink"] = 0
    from clickwheel import actions

    device = actions.require_ipod(cfg)
    device["mhlt"].append({"dbid": 12, "trackID": 8, "title": "Other"})
    result = runner.invoke(app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert calls[1]["pc_file_paths"] == {11: str(tmp_path / "track.mp3")}


def test_cover_only_update_does_not_drop_smart_playlists(tmp_path, monkeypatch):
    from clickwheel import actions

    cfg, calls, track = _artless_playlist(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "clickwheel.ipod.read_ipod",
        lambda _: {"mhlt": [track], "mhlp_smart": [{"Title": "Smart mix"}]},
    )
    diff = actions.Diff(playlist="p", artwork_sources=[{**track, "path": "track.mp3"}])
    assert not actions.backfill_ipod_artwork(cfg, diff)
    assert calls == []


def test_artwork_backfill_creates_missing_playlist(tmp_path, monkeypatch):
    import pytest
    from typer.testing import CliRunner

    from clickwheel import actions, cli

    pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    cfg, calls, _ = _artless_playlist(tmp_path, monkeypatch)
    device = actions.require_ipod(cfg)
    device["mhlp"] = []
    device["mhlt"].append({"dbid": 12, "trackID": 8, "title": "Other"})
    result = CliRunner().invoke(cli.app, ["sync", "p", "--no-scan"], input="y\n")
    assert result.exit_code == 0, result.output
    assert calls[0]["pc_file_paths"] == {11: str(tmp_path / "track.mp3")}
    assert [(p.name, p.track_ids) for p in calls[0]["playlists"]] == [("p", [11])]


def test_cover_only_compares_playback_order(tmp_path, monkeypatch):
    import pytest

    from clickwheel import actions
    from clickwheel.db import Database

    pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    cfg, _, track = _artless_playlist(tmp_path, monkeypatch)
    device = actions.require_ipod(cfg)
    other = {**track, "title": "Two", "trackID": 8, "dbid": 12}
    device["mhlt"].append(other)
    items = [{"trackID": 8, "position": 1}, {"trackID": 7, "position": 0}]
    device["mhlp"][0]["items"] = items
    db = Database(cfg.db_path)
    try:
        path = str(tmp_path / "other.mp3")
        db.upsert_track(
            {"artist": "Artist", "album": "Album", "title": "Two", "path": path}
        )
        db.commit()
        db.save_playlist("p", [str(tmp_path / "track.mp3"), path])
        assert actions.compute_diff(cfg, db, "p").device_playlist_matches
        assert items[0]["trackID"] == 8
        # Equal or missing positions retain the stored order.
        items[0]["position"] = 0
        assert not actions.compute_diff(cfg, db, "p").device_playlist_matches
        del items[0]["position"]
        assert not actions.compute_diff(cfg, db, "p").device_playlist_matches
    finally:
        db.close()


def test_already_linked_legacy_cover_is_not_backfilled(tmp_path, monkeypatch):
    import pytest

    from clickwheel import actions
    from clickwheel.db import Database

    pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    cfg, _, track = _artless_playlist(tmp_path, monkeypatch)
    track.update(artworkCount=1, hasArtwork=1, artworkBySongID=True)
    db = Database(cfg.db_path)
    try:
        assert not actions.compute_diff(cfg, db, "p").artwork_sources
        track["artworkBySongID"] = False
        assert actions.compute_diff(cfg, db, "p").artwork_sources
    finally:
        db.close()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "Queen - Greatest Hits - 01 - Bohemian Rhapsody.mp3",
            "F00/0_1_Bohemian_Rhapsody.mp3",
        ),
        ("Beyonc\u00e9 \u2013 Halo.m4a", "F00/0_Beyonc_Halo.m4a"),
    ],
)
def test_copy_tracks_keeps_ipod_locations_short(tmp_path, source, expected):
    """The iPod won't play a track whose location is too long."""
    src = tmp_path / "music" / source
    src.parent.mkdir()
    src.write_bytes(b"audio")

    copied, failed = sync_module.copy_tracks_to_ipod([{"path": str(src)}], tmp_path)

    assert failed == []
    rel = copied[0][1]
    assert rel == expected
    assert len(":iPod_Control:Music:" + rel) <= sync_module.MAX_LOCATION_CHARS
    assert (tmp_path / "iPod_Control" / "Music" / rel).read_bytes() == b"audio"


def _fake_ipod_db(monkeypatch, listed: list[str]) -> None:
    """Make read_ipod return a database that lists the "Fxx/name" files in
    `listed` (read on every call, so a test can add to it)."""
    monkeypatch.setattr(
        "clickwheel.ipod.read_ipod",
        lambda mount: {
            "mhlt": [{"location": f":iPod_Control:Music:{rel}"} for rel in listed]
        },
    )


def _song(tmp_path, name="Song.mp3", data=b"audio"):
    src = tmp_path / "music" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return {"path": str(src)}


def test_copy_tracks_never_overwrites_a_same_named_file(tmp_path, monkeypatch):
    """Same-named files from two syncs both land in F00 and must both survive."""
    listed: list[str] = []
    _fake_ipod_db(monkeypatch, listed)
    rels = []
    for album in ("A", "B"):
        src = tmp_path / album / "01 Intro.mp3"
        src.parent.mkdir()
        src.write_bytes(album.encode())
        copied, _ = sync_module.copy_tracks_to_ipod([{"path": str(src)}], tmp_path)
        rels.append(copied[0][1])
        listed.append(copied[0][1])  # this sync's database write succeeded

    assert rels == ["F00/0_01_Intro.mp3", "F00/1_01_Intro.mp3"]
    music = tmp_path / "iPod_Control" / "Music"
    assert [(music / r).read_bytes() for r in rels] == [b"A", b"B"]


def test_copy_tracks_keeps_same_named_files_from_one_sync(tmp_path):
    """Tracks 0 and 50 of one sync both go to F00, before the database lists
    either of them."""
    tracks = [
        _song(tmp_path / str(i), "01 Intro.mp3", str(i).encode()) for i in range(51)
    ]
    copied, _ = sync_module.copy_tracks_to_ipod(tracks, tmp_path)

    assert [copied[0][1], copied[50][1]] == ["F00/0_01_Intro.mp3", "F00/1_01_Intro.mp3"]
    music = tmp_path / "iPod_Control" / "Music"
    assert (music / copied[0][1]).read_bytes() == b"0"
    assert (music / copied[50][1]).read_bytes() == b"50"


def test_copy_tracks_reuses_a_file_left_by_a_failed_database_write(tmp_path):
    """The copy succeeded but the database write failed, so no database lists
    the file. Syncing again must reuse it, not leave it behind."""
    track = _song(tmp_path)
    for _ in range(2):
        copied, failed = sync_module.copy_tracks_to_ipod([track], tmp_path)

    assert failed == [] and copied[0][1] == "F00/0_Song.mp3"
    f00 = tmp_path / "iPod_Control" / "Music" / "F00"
    assert [p.name for p in f00.iterdir()] == ["0_Song.mp3"]


def test_copy_tracks_leaves_no_partial_copies(tmp_path, monkeypatch):
    """Two copies that fail partway (disk full), then one that succeeds,
    leave exactly one complete file."""
    track = _song(tmp_path)
    real_copy = shutil.copy
    failures = 2

    def flaky_copy(src, dest):
        nonlocal failures
        if failures:
            failures -= 1
            Path(dest).write_bytes(b"au")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(src, dest)

    monkeypatch.setattr(sync_module.shutil, "copy", flaky_copy)
    runs = [sync_module.copy_tracks_to_ipod([track], tmp_path) for _ in range(3)]

    assert [len(failed) for _, failed in runs] == [1, 1, 0]
    f00 = tmp_path / "iPod_Control" / "Music" / "F00"
    assert [p.name for p in f00.iterdir()] == ["0_Song.mp3"]
    assert (f00 / "0_Song.mp3").read_bytes() == b"audio"


def test_copy_tracks_overwrites_nothing_if_database_unreadable(tmp_path, monkeypatch):
    """Without a readable database no file can be known to be a leftover."""

    def unreadable(mount):
        raise OSError("simulated read failure")

    monkeypatch.setattr("clickwheel.ipod.read_ipod", unreadable)
    f00 = tmp_path / "iPod_Control" / "Music" / "F00"
    f00.mkdir(parents=True)
    (f00 / "0_Song.mp3").write_bytes(b"another track")

    copied, _ = sync_module.copy_tracks_to_ipod([_song(tmp_path)], tmp_path)

    assert copied[0][1] == "F00/1_Song.mp3"
    assert (f00 / "0_Song.mp3").read_bytes() == b"another track"
