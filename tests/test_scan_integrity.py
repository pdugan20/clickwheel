"""Preserve saved music across rescans, errors, and large selections."""

import os
import sqlite3
from pathlib import Path

import pytest

from clickwheel import actions, autoscan
from clickwheel._sync_detail import detail_for_paths
from clickwheel.config import Config


@pytest.fixture
def indexed(tmp_path, music_dir_with_mp3, tmp_db):
    cfg = Config(music_dir=music_dir_with_mp3, project_dir=tmp_path)
    path = next(cfg.music_dir.rglob("*.mp3"))
    actions.scan_library(cfg, tmp_db)
    tmp_db.save_playlist("Mix", [str(path)])
    return cfg, path


@pytest.mark.parametrize("interrupt", [False, True])
def test_rescan_preserves_references(indexed, tmp_db, interrupt):
    cfg, path = indexed
    before = tmp_db.get_playlist("Mix")[0]["id"]

    if interrupt:

        def stop(_):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            actions.scan_library(cfg, tmp_db, full=True, on_progress=stop)
    else:
        actions.scan_library(cfg, tmp_db, full=True)
    assert [t["id"] for t in tmp_db.get_playlist("Mix")] == [before]
    assert str(path) in tmp_db.get_all_tracked_paths()
    assert not tmp_db.conn.in_transaction


def test_unreadable_album_keeps_tracks(indexed, tmp_db, monkeypatch):
    cfg, path = indexed
    real = os.scandir

    def scandir(folder):
        if not isinstance(folder, int) and Path(folder) == path.parent:
            raise PermissionError("share unavailable")
        return real(folder)

    monkeypatch.setattr(os, "scandir", scandir)
    result = actions.scan_library(cfg, tmp_db)
    assert result.errors == 1 and result.missing == 0
    assert actions.heal_playlist(tmp_db, "Mix")["remaining"] == 1
    assert autoscan.should_auto_scan(cfg, tmp_db)[0]


def test_returned_file_visible_immediately(indexed, tmp_db):
    cfg, path = indexed
    tmp_db.mark_missing({str(path)})
    with path.open("ab") as stream:
        stream.write(b" ")
    actions.scan_library(cfg, tmp_db)
    assert actions.heal_playlist(tmp_db, "Mix")["remaining"] == 1
    assert str(path) in tmp_db.get_all_tracked_paths()


def test_probe_does_not_absorb_mid_scan_change(indexed, tmp_db):
    cfg, _ = indexed

    def change(_):
        other = cfg.music_dir / "Another Artist"
        other.mkdir()
        stamp = cfg.music_dir.stat().st_mtime + 10
        os.utime(other, (stamp, stamp))

    actions.scan_library(cfg, tmp_db, on_progress=change)
    assert autoscan.should_auto_scan(cfg, tmp_db)[0]


def test_empty_stats_are_numbers(tmp_db):
    assert set(tmp_db.get_stats().values()) == {0}


@pytest.mark.parametrize(
    "check",
    [
        actions.calc_size_of_paths,
        detail_for_paths,
        "album_metadata_complete",
        "album_genres_complete",
    ],
)
def test_path_queries_respect_sqlite_limits(populated_db, check):
    db = populated_db
    paths = sorted(db.get_all_tracked_paths())
    db.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
    if isinstance(check, str):
        assert getattr(db, check)(paths)
        assert not getattr(db, check)([*paths, "/unknown"])
    elif check is detail_for_paths:
        assert check(db, paths + paths) == "20 MB · 2 albums"
    else:
        assert check(db, paths + paths) == 21_000_000


def cache_conversion(cfg, db, source):
    from shutil import copy2

    from clickwheel.library import scan_file

    output = cfg.transcode_dir / "Album" / "Song.mp3"
    output.parent.mkdir(parents=True)
    copy2(source, output)
    db.upsert_track(scan_file(output))
    db.record_transcode("Song.flac", 1.0, str(output), 320)
    db.save_playlist("Converted", [str(output), str(source)])
    return output


def test_full_scan_marks_deleted_conversion_missing_and_preserves_ids(indexed, tmp_db):
    cfg, source = indexed
    output = cache_conversion(cfg, tmp_db, source)
    ids = [track["id"] for track in tmp_db.get_playlist("Converted")]
    output.unlink()
    missing = actions.scan_library(cfg, tmp_db, full=True)
    assert missing.missing == 1 and missing.errors == 0
    assert str(output) not in tmp_db.get_all_tracked_paths()
    assert [t["id"] for t in tmp_db.get_missing_tracks_in_playlist("Converted")] == ids[
        :1
    ]
    assert actions.scan_library(cfg, tmp_db, full=True).missing == 0
    output.write_bytes(source.read_bytes())
    actions.scan_library(cfg, tmp_db, full=True)
    assert not tmp_db.get_missing_tracks_in_playlist("Converted")
    assert [track["id"] for track in tmp_db.get_playlist("Converted")] == ids
    output.unlink()
    actions.scan_library(cfg, tmp_db, full=True)
    assert actions.heal_playlist(tmp_db, "Converted")["remaining"] == 1


@pytest.mark.parametrize("offline", [False, True])
def test_unavailable_conversion_is_not_a_deletion(
    indexed, tmp_db, monkeypatch, offline
):
    cfg, source = indexed
    output = cache_conversion(cfg, tmp_db, source)
    stat = Path.stat

    def unavailable(p, *a, **kw):
        if p == output or (offline and p.is_relative_to(cfg.transcode_dir)):
            if offline:
                raise FileNotFoundError("volume offline")
            raise PermissionError("read denied")
        return stat(p, *a, **kw)

    monkeypatch.setattr(Path, "stat", unavailable)
    result = actions.scan_library(cfg, tmp_db, full=True)
    assert result.errors == 1 and result.missing == 0
    assert actions.heal_playlist(tmp_db, "Converted")["remaining"] == 2
