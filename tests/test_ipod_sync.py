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
