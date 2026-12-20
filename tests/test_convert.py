"""Tests for FLAC→MP3 conversion: transcode module + actions.convert_tracks."""

from __future__ import annotations

from pathlib import Path

import pytest

# A minimal valid MP3 frame (matches tests/conftest.py music_dir_with_mp3).
MP3_BYTES = (b"\xff\xfb\x90\x00" + b"\x00" * 413) * 10


def test_transcode_to_mp3_invokes_ffmpeg_and_moves(tmp_path, monkeypatch):
    from clickwheel import transcode

    src = tmp_path / "a.flac"
    src.write_bytes(b"fakeflac")
    dest = tmp_path / "out" / "a.mp3"
    captured = {}

    class FakeProc:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(MP3_BYTES)  # write the .part file
        return FakeProc()

    import subprocess as _sp

    monkeypatch.setattr(_sp, "run", fake_run)
    transcode.transcode_to_mp3(src, dest, 320, "/usr/bin/ffmpeg")

    assert dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()
    assert "libmp3lame" in captured["cmd"]
    assert "320k" in captured["cmd"]


def test_transcode_to_mp3_raises_on_failure(tmp_path, monkeypatch):
    from clickwheel import transcode

    class FakeProc:
        returncode = 1
        stderr = "boom"

    import subprocess as _sp

    monkeypatch.setattr(_sp, "run", lambda *a, **k: FakeProc())
    src = tmp_path / "a.flac"
    src.write_bytes(b"x")
    with pytest.raises(transcode.TranscodeError):
        transcode.transcode_to_mp3(src, tmp_path / "o.mp3", 320, "/usr/bin/ffmpeg")


def test_transcode_to_mp3_real_ffmpeg(tmp_path):
    """Integration: run the real ffmpeg command on art + no-art FLACs."""
    import subprocess

    from mutagen.id3 import ID3

    from clickwheel import transcode

    ffmpeg = transcode.find_ffmpeg()
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed")

    # FLAC with no embedded cover art.
    noart = tmp_path / "noart.flac"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "flac",
            str(noart),
        ],
        capture_output=True,
        check=True,
    )
    out_noart = tmp_path / "out" / "noart.mp3"
    transcode.transcode_to_mp3(noart, out_noart, 320, ffmpeg)
    assert out_noart.exists() and out_noart.stat().st_size > 0

    # FLAC WITH embedded cover art.
    cover = tmp_path / "cover.png"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=120x120:d=1",
            "-frames:v",
            "1",
            str(cover),
        ],
        capture_output=True,
        check=True,
    )
    art = tmp_path / "art.flac"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-i",
            str(cover),
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "flac",
            "-c:v",
            "copy",
            "-disposition:v",
            "attached_pic",
            str(art),
        ],
        capture_output=True,
        check=True,
    )
    out_art = tmp_path / "out" / "art.mp3"
    transcode.transcode_to_mp3(art, out_art, 320, ffmpeg)
    assert out_art.exists() and out_art.stat().st_size > 0

    assert ID3(out_art).getall("APIC"), "conversion lost the embedded cover"


def _make_flac_source(tmp_db, music_dir, name="01 bad idea right.flac"):
    flac = music_dir / "Olivia Rodrigo" / "GUTS" / name
    flac.parent.mkdir(parents=True, exist_ok=True)
    flac.write_bytes(b"fakeflac")
    tmp_db.upsert_track(
        {
            "path": str(flac),
            "title": "bad idea right!",
            "artist": "Olivia Rodrigo",
            "album_artist": "Olivia Rodrigo",
            "album": "GUTS",
            "format": "flac",
            "track_number": 1,
            "disc_number": 1,
            "file_size": 8,
            "mtime": flac.stat().st_mtime,
            "duration_seconds": 180.0,
        }
    )
    tmp_db.commit()
    return flac


def _patch_transcode(monkeypatch):
    from clickwheel import transcode

    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")

    def fake(src, dest, bitrate, ffmpeg):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(MP3_BYTES)

    monkeypatch.setattr(transcode, "transcode_to_mp3", fake)


def test_convert_tracks_transcodes_and_indexes(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    flac = _make_flac_source(tmp_db, music)
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    result = actions.convert_tracks(
        cfg,
        tmp_db,
        scopes=[{"artist": "Olivia Rodrigo", "album": "GUTS"}],
        bitrate=320,
    )

    assert len(result.converted) == 1
    out = Path(result.converted[0])
    assert out.exists() and out.suffix == ".mp3"
    assert str(out) in tmp_db.get_all_tracked_paths()  # indexed as playable mp3
    assert tmp_db.get_transcode(str(flac)) is not None  # cached


def test_convert_tracks_is_idempotent(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    flac = _make_flac_source(tmp_db, music)
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)
    scopes = [{"artist": "Olivia Rodrigo", "album": "GUTS"}]

    actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)
    second = actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)

    assert second.converted == []
    assert second.skipped == [str(flac)]


def test_convert_tracks_raises_without_ffmpeg(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions, transcode
    from clickwheel.config import Config

    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: None)
    cfg = Config(music_dir=tmp_path, project_dir=tmp_path)
    with pytest.raises(actions.FfmpegNotFoundError):
        actions.convert_tracks(cfg, tmp_db, all_flac=True)


def test_convert_tracks_multidisc_no_collision(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    base = music / "Artist" / "Album"
    for disc in (1, 2):
        folder = base / f"Disc {disc}"
        folder.mkdir(parents=True)
        flac = folder / "01 Track.flac"
        flac.write_bytes(b"flac")
        tmp_db.upsert_track(
            {
                "path": str(flac),
                "title": "Track",
                "artist": "Artist",
                "album_artist": "Artist",
                "album": "Album",
                "format": "flac",
                "track_number": 1,
                "disc_number": disc,
                "file_size": 4,
                "mtime": flac.stat().st_mtime,
                "duration_seconds": 180.0,
            }
        )
    tmp_db.commit()
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    result = actions.convert_tracks(
        cfg, tmp_db, scopes=[{"artist": "Artist", "album": "Album"}], bitrate=320
    )

    assert len(result.converted) == 2
    assert len(set(result.converted)) == 2  # distinct dest paths, nothing overwritten


def test_scan_does_not_mark_converted_tracks_missing(tmp_db, tmp_path):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    cfg = Config(music_dir=music, project_dir=tmp_path)

    # A converted mp3 indexed under transcode_dir (OUTSIDE music_dir).
    conv_path = str(cfg.transcode_dir / "A" / "B" / "x.mp3")
    tmp_db.upsert_track(
        {
            "path": conv_path,
            "format": "mp3",
            "artist": "A",
            "album": "B",
            "file_size": 1,
            "mtime": 1.0,
        }
    )
    # A real library track that has since vanished from disk.
    gone = str(music / "gone.mp3")
    tmp_db.upsert_track(
        {
            "path": gone,
            "format": "mp3",
            "artist": "C",
            "album": "D",
            "file_size": 1,
            "mtime": 1.0,
        }
    )
    tmp_db.commit()

    actions.scan_library(cfg, tmp_db)  # incremental

    tracked = tmp_db.get_all_tracked_paths()
    assert conv_path in tracked  # converted track preserved
    assert gone not in tracked  # vanished library track flagged missing


def test_full_scan_reindexes_converted_tracks(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    _make_flac_source(tmp_db, music)
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    result = actions.convert_tracks(
        cfg, tmp_db, scopes=[{"artist": "Olivia Rodrigo", "album": "GUTS"}], bitrate=320
    )
    out = result.converted[0]
    assert out in tmp_db.get_all_tracked_paths()

    # A full rescan clears the index and rebuilds from music_dir — it must also
    # re-index converted MP3s (which live outside music_dir) from the cache.
    actions.scan_library(cfg, tmp_db, full=True)
    assert out in tmp_db.get_all_tracked_paths()


def test_convert_tracks_force_reconverts(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    _make_flac_source(tmp_db, music)
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)
    scopes = [{"artist": "Olivia Rodrigo", "album": "GUTS"}]

    actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)
    forced = actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320, force=True)

    assert len(forced.converted) == 1  # re-converted despite cache hit
    assert forced.skipped == []


def test_convert_tracks_stale_source_reconverts(tmp_db, tmp_path, monkeypatch):
    import os

    from clickwheel import actions
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    flac = _make_flac_source(tmp_db, music)
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)
    scopes = [{"artist": "Olivia Rodrigo", "album": "GUTS"}]

    actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)

    # Simulate the FLAC being re-ripped: bump its mtime.
    new_mtime = flac.stat().st_mtime + 10
    os.utime(flac, (new_mtime, new_mtime))

    second = actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)
    assert len(second.converted) == 1  # mtime changed → cache miss → reconvert
    assert second.skipped == []


def test_convert_tracks_aggregates_failures(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions, transcode
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    _make_flac_source(tmp_db, music)
    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")

    def boom(src, dest, bitrate, ffmpeg):
        raise transcode.TranscodeError(str(src), "ffmpeg exploded")

    monkeypatch.setattr(transcode, "transcode_to_mp3", boom)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    result = actions.convert_tracks(
        cfg, tmp_db, scopes=[{"artist": "Olivia Rodrigo", "album": "GUTS"}], bitrate=320
    )
    assert result.converted == []
    assert len(result.failed) == 1
    assert result.failed[0]["reason"] == "ffmpeg exploded"


def test_convert_command_registered():
    from typer.testing import CliRunner

    from clickwheel.cli import app

    result = CliRunner().invoke(app, ["convert", "--help"])
    assert result.exit_code == 0
    assert "Convert FLAC" in result.output


def test_fit_filename(tmp_path):
    from clickwheel.actions import _fit_filename

    album = tmp_path / "Artist" / "Album"
    fits = album / ("x" * 240 + ".mp3")  # 249 bytes with ".part": accepted
    assert _fit_filename(fits) == fits
    assert list(album.iterdir()) == []  # trying the name leaves nothing behind

    # Too long everywhere: over 255 characters (macOS) and bytes (Linux).
    long_a = album / ("\u2012" * 260 + " a.mp3")
    long_b = album / ("\u2012" * 260 + " b.mp3")
    fit_a = _fit_filename(long_a)
    assert fit_a.parent == album and fit_a.suffix == ".mp3"
    assert len((fit_a.name + ".part").encode("utf-8")) <= 255
    assert fit_a.name.startswith("\u2012") and "\ufffd" not in fit_a.name
    assert _fit_filename(long_a) == fit_a  # same name on every run
    assert _fit_filename(long_b) != fit_a  # different names stay apart


def test_reconvert_keeps_long_name_that_fits(tmp_db, tmp_path, monkeypatch):
    """main converts a FLAC whose MP3 name is 244 bytes (249 with ".part").
    Reconverting it must overwrite that MP3, not add a shortened second copy
    that gets indexed as a duplicate track."""
    from clickwheel import actions
    from clickwheel.config import Config
    from clickwheel.library import scan_file

    music = tmp_path / "music"
    music.mkdir()
    flac = _make_flac_source(tmp_db, music, name="x" * 240 + ".flac")
    _patch_transcode(monkeypatch)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    # What a conversion on main leaves: the MP3, its track row and cache row.
    old = (cfg.transcode_dir / flac.relative_to(music)).with_suffix(".mp3")
    old.parent.mkdir(parents=True)
    old.write_bytes(MP3_BYTES)
    tmp_db.upsert_track(scan_file(old))
    tmp_db.record_transcode(str(flac), flac.stat().st_mtime, str(old), 320)

    result = actions.convert_tracks(
        cfg,
        tmp_db,
        scopes=[{"artist": "Olivia Rodrigo", "album": "GUTS"}],
        bitrate=320,
        force=True,
    )
    assert result.converted == [str(old)]
    assert list(cfg.transcode_dir.rglob("*.mp3")) == [old]
    playable_mp3s = [p for p in tmp_db.get_all_tracked_paths() if p.endswith(".mp3")]
    assert playable_mp3s == [str(old)]


def test_convert_tracks_shortens_long_names(tmp_db, tmp_path, monkeypatch):
    """A name that fits on the source disk can be too long for the output
    once ".part" is added while transcoding."""
    from clickwheel import actions, transcode
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    flac = _make_flac_source(tmp_db, music, name="x" * 250 + ".flac")
    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")

    def fake(src, dest, bitrate, ffmpeg):
        # Like transcode_to_mp3: write "<name>.part", then rename it.
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(MP3_BYTES)
        part.replace(dest)

    monkeypatch.setattr(transcode, "transcode_to_mp3", fake)
    cfg = Config(music_dir=music, project_dir=tmp_path)
    scopes = [{"artist": "Olivia Rodrigo", "album": "GUTS"}]

    result = actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)
    assert result.failed == []
    out = Path(result.converted[0])
    assert out.exists() and len((out.name + ".part").encode("utf-8")) <= 255
    again = actions.convert_tracks(cfg, tmp_db, scopes=scopes, bitrate=320)
    assert again.skipped == [str(flac)]


def test_convert_tracks_records_os_errors(tmp_db, tmp_path, monkeypatch):
    from clickwheel import actions, transcode
    from clickwheel.config import Config

    music = tmp_path / "music"
    music.mkdir()
    _make_flac_source(tmp_db, music)
    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")

    def disk_full(src, dest, bitrate, ffmpeg):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(transcode, "transcode_to_mp3", disk_full)
    cfg = Config(music_dir=music, project_dir=tmp_path)

    result = actions.convert_tracks(
        cfg, tmp_db, scopes=[{"artist": "Olivia Rodrigo", "album": "GUTS"}], bitrate=320
    )
    assert len(result.failed) == 1
    assert "No space left" in result.failed[0]["reason"]


@pytest.mark.parametrize("overlap", [True, False])
def test_convert_protects_existing_music(tmp_db, mock_config, monkeypatch, overlap):
    from clickwheel import actions

    src = _make_flac_source(tmp_db, mock_config.music_dir)
    _patch_transcode(monkeypatch)
    if overlap:
        mock_config.transcode_dir = mock_config.music_dir
    dest = (
        mock_config.transcode_dir / src.relative_to(mock_config.music_dir)
    ).with_suffix(".mp3")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"original")
    result = actions.convert_tracks(mock_config, tmp_db, all_flac=True, force=True)
    assert dest.read_bytes() == b"original"
    assert len(result.failed) == 1 and not result.converted


def test_failed_index_can_retry(tmp_db, mock_config, monkeypatch):
    from clickwheel import actions

    src = _make_flac_source(tmp_db, mock_config.music_dir)
    _patch_transcode(monkeypatch)
    with monkeypatch.context() as sub:
        sub.setattr(actions, "scan_file", lambda _: None)
        result = actions.convert_tracks(mock_config, tmp_db, all_flac=True)
    assert result.failed and not result.converted
    assert tmp_db.get_transcode(str(src)) is None
    assert actions.convert_tracks(mock_config, tmp_db, all_flac=True).converted


@pytest.mark.parametrize("setting", ["bitrate", "dir"])
def test_convert_cache_depends_on_settings(tmp_db, mock_config, monkeypatch, setting):
    from clickwheel import actions

    src = _make_flac_source(tmp_db, mock_config.music_dir)
    _patch_transcode(monkeypatch)
    actions.convert_tracks(mock_config, tmp_db, all_flac=True, bitrate=128)
    if setting == "dir":
        mock_config.transcode_dir = mock_config.project_dir / "new"
    expected = 320 if setting == "bitrate" else 128
    result = actions.convert_tracks(
        mock_config, tmp_db, all_flac=True, bitrate=expected
    )
    assert len(result.converted) == 1
    assert Path(result.converted[0]).is_relative_to(mock_config.transcode_dir)
    assert tmp_db.get_transcode(str(src))["bitrate"] == expected


def test_concurrent_conversions_keep_completed_file(tmp_db, mock_config, monkeypatch):
    from clickwheel import actions, transcode

    src = _make_flac_source(tmp_db, mock_config.music_dir)
    dest = (
        mock_config.transcode_dir / src.relative_to(mock_config.music_dir)
    ).with_suffix(".mp3")
    dest.parent.mkdir(parents=True)
    existing = dest.with_name(dest.name + ".part")
    existing.write_bytes(b"other job")
    _patch_transcode(monkeypatch)
    paths = []

    def fake(src, out, bitrate, ffmpeg):
        paths.append(out)
        if len(paths) == 1:
            assert actions.convert_tracks(
                mock_config, tmp_db, all_flac=True, bitrate=128
            ).converted
        out.write_bytes(MP3_BYTES + bytes([len(paths)]))

    monkeypatch.setattr(transcode, "transcode_to_mp3", fake)
    result = actions.convert_tracks(mock_config, tmp_db, all_flac=True, bitrate=320)
    assert len(set(paths)) == 2
    assert existing.read_bytes() == b"other job"
    assert result.failed and tmp_db.get_transcode(str(src))["bitrate"] == 128


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("at_commit", [False, True])
def test_cache_write_failure_preserves_destination_and_allows_retry(
    tmp_db, mock_config, monkeypatch, existing, at_commit
):
    from clickwheel import actions

    src = _make_flac_source(tmp_db, mock_config.music_dir)
    dest = (
        mock_config.transcode_dir / src.relative_to(mock_config.music_dir)
    ).with_suffix(".mp3")
    _patch_transcode(monkeypatch)
    if existing:
        actions.convert_tracks(mock_config, tmp_db, all_flac=True, bitrate=128)
        before = dest.stat()
    if at_commit:
        tmp_db.conn.executescript("""
            CREATE TABLE deferred_error(
                track INTEGER REFERENCES tracks(id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER cache_full BEFORE INSERT ON transcodes
            BEGIN INSERT INTO deferred_error VALUES (-1); END;
        """)
    else:
        tmp_db.conn.execute("""
            CREATE TRIGGER cache_full BEFORE INSERT ON transcodes
            BEGIN SELECT RAISE(ABORT, 'cache full'); END
        """)
    result = actions.convert_tracks(mock_config, tmp_db, all_flac=True, bitrate=320)
    reason = "FOREIGN KEY" if at_commit else "cache full"
    assert result.failed and reason in result.failed[0]["reason"]
    if existing:
        assert dest.stat().st_ino == before.st_ino
        assert tmp_db.get_transcode(str(src))["bitrate"] == 128
    else:
        assert not dest.exists()
        assert tmp_db.get_transcode(str(src)) is None
        assert str(dest) not in tmp_db.get_all_tracked_paths()
    tmp_db.conn.execute("DROP TRIGGER cache_full")
    retry = actions.convert_tracks(mock_config, tmp_db, all_flac=True, bitrate=320)
    assert retry.converted == [str(dest)]


@pytest.mark.parametrize("rescan", [False, True])
def test_replaced_output_no_longer_belongs_to_converter(
    tmp_db, mock_config, monkeypatch, rescan
):
    from clickwheel import actions

    _make_flac_source(tmp_db, mock_config.music_dir)
    _patch_transcode(monkeypatch)
    result = actions.convert_tracks(mock_config, tmp_db, all_flac=True)
    dest = Path(result.converted[0])
    replacement = MP3_BYTES * 2
    dest.write_bytes(replacement)
    if rescan:
        actions.scan_library(mock_config, tmp_db, full=True)
    second = actions.convert_tracks(mock_config, tmp_db, all_flac=True, force=True)
    assert second.failed and not second.converted
    assert dest.read_bytes() == replacement
