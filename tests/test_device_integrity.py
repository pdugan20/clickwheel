"""Exercise iPod writes against synthetic media and temporary iTunesDBs only."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from clickwheel import actions, cli, ipod
from clickwheel.config import Config
from clickwheel.db import Database
from clickwheel.ipod import sync
from clickwheel.ipod.itunesdb_writer import TrackInfo, write_itunesdb
from clickwheel.ipod.itunesdb_writer.mhyp_writer import PlaylistInfo


@pytest.fixture
def device(tmp_path, sample_track, monkeypatch):
    cfg = Config(
        music_dir=tmp_path / "library",
        project_dir=tmp_path,
        ipod_mount=tmp_path / "device",
        auto_scan=False,
    )
    cfg.music_dir.mkdir()
    (cfg.ipod_mount / "iPod_Control" / "iTunes").mkdir(parents=True)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)
    with closing(Database(cfg.db_path)) as db:
        paths = []
        for n in (1, 2):
            path = cfg.music_dir / f"disc{n}.mp3"
            path.write_bytes(bytes([n]) * 100)
            paths.append(str(path))
            db.upsert_track(
                {
                    **sample_track,
                    "path": str(path),
                    "disc_number": n,
                    "file_size": 100,
                    "has_art": 0,
                }
            )
        db.save_playlist("Mix", paths)
        yield cfg, db, paths


def seed(cfg, discs, *, playlist=None):
    tracks = []
    for n in discs:
        target = cfg.ipod_mount / "iPod_Control" / "Music" / "F02" / f"old{n}.mp3"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes([n]) * 100)
        tracks.append(
            TrackInfo(
                title="Track",
                artist="Artist",
                album="Album",
                size=100,
                location=f":iPod_Control:Music:F02/old{n}.mp3",
                disc_number=n,
                track_number=1,
                dbid=n + 10,
                play_count=5,
            )
        )
    lists = (
        [PlaylistInfo(name=playlist, track_ids=[n + 10 for n in discs])]
        if playlist
        else []
    )
    assert write_itunesdb(str(cfg.ipod_mount), tracks, playlists=lists, backup=False)


def read_device(cfg):
    raw = ipod.read_ipod(cfg.ipod_mount)
    tracks = {t["trackID"]: t for t in ipod.get_ipod_tracks(raw)}
    playlists = {
        p["name"]: [tracks[k]["discNumber"] for k in p["item_track_ids"]]
        for p in ipod.get_ipod_playlists(raw)
    }
    return list(tracks.values()), playlists


def test_same_title_different_discs_survive_real_database_round_trip(device):
    cfg, db, paths = device
    seed(cfg, [1], playlist="Existing")
    diff = actions.compute_diff(cfg, db, "Mix")
    assert [t["path"] for t in diff.to_add] == [paths[1]]
    assert actions.sync_playlist(cfg, db, "Mix", diff=diff).library_updated
    tracks, lists = read_device(cfg)
    assert lists == {"Existing": [1], "Mix": [1, 2]}
    assert next(t for t in tracks if t["discNumber"] == 1)["playCount"] == 5
    assert actions.compute_diff(cfg, db, "Mix").device_playlist_matches
    remove = actions.remove_tracks_from_ipod(cfg, db, [paths[1], paths[1]])
    assert len(remove.removed) == 1
    assert remove.bytes_freed == 100
    tracks, lists = read_device(cfg)
    assert [t["discNumber"] for t in tracks] == [1]
    assert lists == {"Existing": [1], "Mix": [1]}
    raw = ipod.read_ipod(cfg.ipod_mount)
    for playlist in raw["mhlp"]:
        assert playlist["trackCount"] == len(playlist["items"]) == 1


def test_last_track_removal_round_trips_empty_database(device):
    cfg, db, paths = device
    seed(cfg, [1])
    result = actions.remove_tracks_from_ipod(cfg, db, paths[:1])
    assert result.library_updated and len(result.removed) == 1
    assert read_device(cfg) == ([], {})
    assert not (cfg.ipod_mount / "iPod_Control" / "Music" / "F02" / "old1.mp3").exists()


def test_direct_add_deduplicates_and_keeps_both_recordings(device):
    cfg, db, paths = device
    seed(cfg, [1])
    result = actions.add_tracks_to_ipod(cfg, db, paths * 2)
    assert len(result.copied) == 1
    assert result.kept_in_place_count == 1
    assert sorted(t["discNumber"] for t in read_device(cfg)[0]) == [1, 2]


def test_refuse_ambiguous_removal_without_writing(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [1, 2])
    db.conn.execute("UPDATE tracks SET disc_number=NULL")
    db.commit()
    write = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", write)
    with pytest.raises(actions.ClickwheelError, match=r"[Aa]mbiguous"):
        actions.remove_tracks_from_ipod(cfg, db, paths[:1])
    write.assert_not_called()
    assert len(read_device(cfg)[0]) == 2


@pytest.mark.parametrize("operation", ["diff", "add", "remove"])
def test_one_unnumbered_device_track_cannot_stand_for_two_local_discs(
    device, monkeypatch, operation
):
    cfg, db, paths = device
    seed(cfg, [0])
    write = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", write)
    run = {
        "diff": lambda: actions.compute_diff(cfg, db, "Mix"),
        "add": lambda: actions.add_tracks_to_ipod(cfg, db, paths),
        "remove": lambda: actions.remove_tracks_from_ipod(cfg, db, paths[:1]),
    }[operation]
    with pytest.raises(actions.AmbiguousTrackError):
        run()
    write.assert_not_called()
    assert len(read_device(cfg)[0]) == 1


def test_removal_refuses_to_count_unconfirmed_changes(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [1])
    monkeypatch.setattr(sync, "write_ipod_db", lambda *a, **k: False)
    unlink = Mock()
    monkeypatch.setattr(sync, "unlink_ipod_track_files", unlink)
    events = []
    for result in (
        actions.remove_tracks_from_ipod(cfg, db, paths[:1], on_event=events.append),
        actions.remove_artist_from_ipod(cfg, "Artist", on_event=events.append),
    ):
        assert not result.library_updated
        assert result.removed == []
        assert result.bytes_freed == 0
    assert all(not event.ok for event in events)
    unlink.assert_not_called()


def test_failed_unlink_does_not_claim_freed_bytes(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [1, 2])
    monkeypatch.setattr(sync, "unlink_ipod_track_files", lambda *args: 0)
    result = actions.remove_tracks_from_ipod(cfg, db, paths[:1])
    assert result.library_updated
    assert result.bytes_freed == 0
    assert len(read_device(cfg)[0]) == 1


@pytest.mark.parametrize("direct", [True, False])
def test_raw_flac_never_reaches_device_copy(device, monkeypatch, direct):
    cfg, db, _ = device
    seed(cfg, [])
    db.conn.execute("UPDATE tracks SET format='flac'")
    db.commit()
    copy = Mock(return_value=([], []))
    monkeypatch.setattr(sync, "copy_tracks_to_ipod", copy)
    if direct:
        with pytest.raises(actions.UnsupportedTrackError, match="FLAC"):
            actions.add_tracks_to_ipod(cfg, db, [db.get_playlist("Mix")[0]["path"]])
    else:
        with pytest.raises(actions.UnsupportedTrackError, match="FLAC"):
            actions.sync_playlist(cfg, db, "Mix")
    copy.assert_not_called()


def test_preview_copy_and_written_playlist_share_snapshot(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [])
    db.save_playlist("Mix", paths[:1])
    plan = actions.compute_diff(cfg, db, "Mix")
    db.save_playlist("Mix", paths[1:])
    captured = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", captured)
    result = actions.sync_playlist(cfg, db, "Mix", diff=plan)
    assert [t["path"] for t, _ in result.copied] == paths[:1]
    spec = captured.call_args.kwargs["playlist_specs"][0]
    assert [t["path"] for t in spec.tracks] == paths[:1]
    assert [t["path"] for t in db.get_playlist("Mix")] == paths[1:]


def test_cli_retry_preserves_playlist_and_avoids_recopy(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [])
    calls = []
    real_write = sync.write_ipod_db

    def write(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            db.save_playlist("Mix", paths[:1])
            return False
        return real_write(*args, **kwargs)

    monkeypatch.setattr(sync, "write_ipod_db", write)
    copy = Mock(wraps=sync.copy_tracks_to_ipod)
    monkeypatch.setattr(sync, "copy_tracks_to_ipod", copy)
    result = CliRunner().invoke(cli.app, ["sync", "Mix", "--no-scan"], input="y\ny\n")
    assert result.exit_code == 0, result.output
    assert len(calls) == 2 and calls[0] == calls[1]
    copy.assert_called_once()
    assert read_device(cfg)[1] == {"Mix": [1, 2]}


def test_no_new_tracks_can_still_require_a_playlist(device):
    cfg, db, paths = device
    seed(cfg, [1])
    db.save_playlist("Mix", paths[:1])
    args = ["sync", "Mix", "--no-scan"]
    runner = CliRunner()
    result = runner.invoke(cli.app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert read_device(cfg)[1] == {"Mix": [1]}
    assert "up to date" in runner.invoke(cli.app, args).output
    seed(cfg, [1, 2], playlist="Mix")
    assert not actions.compute_diff(cfg, db, "Mix").device_playlist_matches
    preview = runner.invoke(cli.app, ["diff", "Mix", "--no-scan"])
    assert "to remove" not in preview.output.lower()
    assert "kept" in preview.output.lower()


def test_failed_copy_has_failed_event_and_leaves_device_unchanged(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [])
    db.save_playlist("Mix", paths[:1])
    Path(paths[0]).unlink()
    events = []
    write = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", write)
    result = actions.sync_playlist(cfg, db, "Mix", on_event=events.append)
    assert len(events) == 1 and not events[0].ok
    assert not result.copied and len(result.failed) == 1
    write.assert_not_called()


def test_preserve_playlist_when_copy_only_partially_succeeds(device):
    cfg, db, paths = device
    seed(cfg, [3], playlist="Mix")
    Path(paths[1]).unlink()
    events = []
    result = actions.sync_playlist(
        cfg, db, "Mix", on_conflict="replace", on_event=events.append
    )
    assert [e.ok for e in events] == [True, False]
    assert len(result.failed) == 1 and len(result.copied) == 1
    assert read_device(cfg)[1] == {"Mix": [3]}


def test_merge_stops_when_dataset_or_playlist_cannot_be_preserved(device, monkeypatch):
    cfg, db, _paths = device
    writer = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_itunesdb", writer)
    copied = [(db.get_playlist("Mix")[0], "F00/new.mp3")]
    for data in (
        {},
        {"mhlt": [], "mhlp_smart": [{"Title": "Unrelated"}]},
        {"mhlt": [], "mhlp": [{"Title": "Broken", "isSmartPlaylist": True}]},
        {"mhlt": [], "mhlp": [{"Title": "Other", "items": [{"trackID": 7}]}]},
    ):
        monkeypatch.setattr(ipod, "read_ipod", lambda _, data=data: data)
        assert not sync.write_ipod_db(cfg.ipod_mount, copied)
    writer.assert_not_called()


def test_sync_preserves_playlist_rules_and_device_categories(device):
    from clickwheel.ipod.itunesdb_writer.mhod_spl_writer import (
        SmartPlaylistPrefs,
        SmartPlaylistRule,
        SmartPlaylistRules,
    )

    cfg, db, _ = device
    track = TrackInfo(
        title="Another",
        artist="A",
        album="B",
        dbid=222,
        location=":iPod_Control:Music:F01:old.mp3",
    )
    mix = PlaylistInfo(
        name="Favorites",
        playlist_id=111,
        track_ids=[222],
        sortorder=3,
        smart_prefs=SmartPlaylistPrefs(check_limits=True, limit_value=7),
        smart_rules=SmartPlaylistRules(
            conjunction="OR", rules=[SmartPlaylistRule(string_value="Another")]
        ),
    )
    category = PlaylistInfo(
        name="Music",
        playlist_id=333,
        master=True,
        mhsd5_type=1,
        smart_prefs=SmartPlaylistPrefs(),
        smart_rules=SmartPlaylistRules(
            rules=[SmartPlaylistRule(field_id=0x3C, action_id=1, from_value=1)]
        ),
    )
    assert write_itunesdb(
        str(cfg.ipod_mount),
        [track],
        playlists=[mix],
        smart_playlists=[category],
        backup=False,
    )
    before = ipod.read_ipod(cfg.ipod_mount)
    assert ipod.get_ipod_playlists(before)[0]["is_smart"]
    assert actions.sync_playlist(cfg, db, "Mix").library_updated
    after = ipod.read_ipod(cfg.ipod_mount)
    for key, name in (("mhlp", "Favorites"), ("mhlp_smart", "Music")):
        old = next(p for p in before[key] if p["Title"] == name)
        new = next(p for p in after[key] if p["Title"] == name)
        for field in (
            "playlistID",
            "isMaster",
            "sortOrder",
            "mhsd5Type",
            "smartPlaylistData",
            "smartPlaylistRules",
            "rawMhod100",
        ):
            assert new[field] == old[field]
    tracks = {t["trackID"]: t["dbid"] for t in ipod.get_ipod_tracks(after)}
    favorites = next(
        p for p in ipod.get_ipod_playlists(after) if p["name"] == "Favorites"
    )
    assert [tracks[tid] for tid in favorites["item_track_ids"]] == [222]


def test_pending_retry_preserves_both_recordings_with_colliding_names(
    device, sample_track, monkeypatch
):
    cfg, db, _ = device
    seed(cfg, [])
    # Equal sizes, same short name, different last byte.
    paths = []
    for i, name in enumerate(["01 - Intro.mp3", "01 Intro.mp3"]):
        path = cfg.music_dir / name
        path.write_bytes(b"a" * 99 + bytes([i]))
        paths.append(str(path))
        db.upsert_track(
            {**sample_track, "path": str(path), "file_size": 100, "title": path.stem}
        )
    db.commit()

    with monkeypatch.context() as m:
        m.setattr(sync, "write_itunesdb", Mock(return_value=False))
        pending = actions.add_tracks_to_ipod(cfg, db, paths[:1])
    assert pending.copied and not pending.library_updated
    second = actions.add_tracks_to_ipod(cfg, db, paths[1:])
    assert second.library_updated and second.copied
    assert actions.retry_ipod_db_write(cfg, pending)

    music = cfg.ipod_mount / "iPod_Control" / "Music"
    actual = {
        t["title"]: (
            music / t["location"].removeprefix(":iPod_Control:Music:")
        ).read_bytes()
        for t in read_device(cfg)[0]
    }
    assert actual == {Path(p).stem: Path(p).read_bytes() for p in paths}
    assert pending.copied[0][1] != second.copied[0][1]


def test_stale_retry_cannot_replace_a_recording_that_now_owns_the_path(device):
    cfg, db, _ = device
    seed(cfg, [])
    track = db.get_playlist("Mix")[0]
    pending, failed = sync.copy_tracks_to_ipod([track], cfg.ipod_mount)
    assert pending and not failed
    # Another transfer committed this same byte-identical file under its own title.
    other = {**track, "title": "Other"}
    copied, failed = sync.copy_tracks_to_ipod([other], cfg.ipod_mount)
    assert copied[0][1] == pending[0][1] and not failed
    assert sync.write_ipod_db(cfg.ipod_mount, copied)

    database = cfg.ipod_mount / "iPod_Control" / "iTunes" / "iTunesDB"
    before = database.read_bytes()
    assert not actions.retry_ipod_db_write(cfg, actions.SyncResult(copied=pending))
    assert database.read_bytes() == before
    assert [t["title"] for t in read_device(cfg)[0]] == ["Other"]

    # A fresh add can allocate a new location and keep both records.
    result = actions.add_tracks_to_ipod(cfg, db, [track["path"]])
    assert result.library_updated and result.copied[0][1] != copied[0][1]
    assert {t["title"] for t in read_device(cfg)[0]} == {"Other", track["title"]}
    again = actions.add_tracks_to_ipod(cfg, db, [track["path"]])
    assert again.library_updated and not again.copied


def test_source_read_error_does_not_remove_an_unlisted_file(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [])
    folder = cfg.ipod_mount / "iPod_Control" / "Music" / "F00"
    folder.mkdir(parents=True)
    original = folder / "0_disc1.mp3"
    original.write_bytes(b"pending")
    copy = Mock(side_effect=OSError("cannot read source"))
    monkeypatch.setattr(sync.shutil, "copy", copy)
    result = actions.add_tracks_to_ipod(cfg, db, paths[:1])
    copy.assert_called_once()
    assert result.failed and not result.copied
    assert list(folder.iterdir()) == [original]
    assert original.read_bytes() == b"pending"


def test_cancelled_retry_keeps_reused_file_and_removes_only_new_copy(device):
    cfg, db, paths = device
    seed(cfg, [])
    old, failed = sync.copy_tracks_to_ipod(db.get_playlist("Mix")[:1], cfg.ipod_mount)
    assert old and not failed
    previous = cfg.ipod_mount / "iPod_Control" / "Music" / old[0][1]
    cancelled = Event()

    def stop_after_second(event):
        if event.current == 2:
            cancelled.set()

    with pytest.raises(actions.TransferCancelledError):
        actions.add_tracks_to_ipod(
            cfg, db, paths, cancelled=cancelled, on_event=stop_after_second
        )
    assert list(cfg.ipod_mount.rglob("*.mp3")) == [previous]
    assert previous.read_bytes() == Path(paths[0]).read_bytes()
    assert read_device(cfg)[0] == []


def test_cancelled_transfer_keeps_file_claimed_by_another_sync(device):
    cfg, db, paths = device
    seed(cfg, [])
    cancelled = Event()

    def finish_another_sync(event):
        # The first transfer has copied the bytes but has not written the DB.
        other = actions.add_tracks_to_ipod(cfg, db, paths[:1])
        assert other.library_updated and other.copied
        cancelled.set()

    with pytest.raises(actions.TransferCancelledError):
        actions.add_tracks_to_ipod(
            cfg, db, paths, cancelled=cancelled, on_event=finish_another_sync
        )
    [track], _ = read_device(cfg)
    target = cfg.ipod_mount / track["location"].lstrip(":").replace(":", "/")
    assert target.read_bytes() == Path(paths[0]).read_bytes()


@pytest.mark.parametrize("error", [OSError("read failed"), FileNotFoundError()])
def test_cancellation_leaves_copies_alone_if_database_cannot_be_checked(
    device, monkeypatch, error
):
    cfg, db, paths = device
    seed(cfg, [])
    cancelled = Event()

    def lose_database(event):
        monkeypatch.setattr(ipod, "read_ipod", Mock(side_effect=error))
        cancelled.set()

    with pytest.raises(actions.TransferCancelledError):
        actions.add_tracks_to_ipod(
            cfg, db, paths, cancelled=cancelled, on_event=lose_database
        )
    [copy] = cfg.ipod_mount.rglob("*.mp3")
    assert copy.read_bytes() == Path(paths[0]).read_bytes()


def test_cancelled_copy_preserves_existing_files_and_database(device, monkeypatch):
    cfg, db, paths = device
    seed(cfg, [])
    folder = cfg.ipod_mount / "iPod_Control" / "Music" / "F00"
    folder.mkdir(parents=True)
    existing = folder / Path(paths[0]).name
    existing.write_bytes(b"original")
    cancelled = Event()
    events = []

    def stop_after_first(event):
        events.append(event)
        cancelled.set()

    write = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", write)
    with pytest.raises(actions.ClickwheelError, match="cancelled"):
        actions.add_tracks_to_ipod(
            cfg, db, paths, cancelled=cancelled, on_event=stop_after_first
        )
    assert len(events) == 1
    assert list(cfg.ipod_mount.rglob("*.mp3")) == [existing]
    assert existing.read_bytes() == b"original"
    write.assert_not_called()


def test_cli_unresolved_database_failure_and_copy_failure_exit_nonzero(
    device, monkeypatch
):
    cfg, _db, paths = device
    seed(cfg, [])
    args = ["sync", "Mix", "--no-scan"]
    runner = CliRunner()
    write = Mock(return_value=False)
    monkeypatch.setattr(sync, "write_ipod_db", write)
    retry = runner.invoke(cli.app, args, input="y\ny\n")
    assert retry.exit_code == 1 and "Still" in retry.output
    assert write.call_count == 2
    declined = runner.invoke(cli.app, args, input="y\nn\n")
    assert declined.exit_code == 1
    for path in paths:
        Path(path).unlink()
    failed = runner.invoke(cli.app, args, input="y\n")
    assert failed.exit_code == 1
    assert "OK" not in failed.output and "Failed" in failed.output
    assert "Retry updating" not in failed.output


def test_order_only_update_needs_separate_confirmation_and_keeps_extras(device):
    cfg, _db, _ = device
    seed(cfg, [2, 1, 3], playlist="Mix")
    runner = CliRunner()
    preview = runner.invoke(cli.app, ["diff", "Mix", "--no-scan"])
    assert "to remove" not in preview.output.lower()
    assert "kept" in preview.output.lower()
    args = ["sync", "Mix", "--no-scan"]
    declined = runner.invoke(cli.app, args, input="n\n")
    assert declined.exit_code == 0 and "Replace" in declined.output
    assert read_device(cfg)[1] == {"Mix": [2, 1, 3]}
    confirmed = runner.invoke(cli.app, args, input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    tracks, lists = read_device(cfg)
    assert len(tracks) == 3 and lists == {"Mix": [1, 2]}
