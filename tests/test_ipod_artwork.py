"""Exercise the binary writers on a temporary iPod with the artwork extra."""

import io
import os
from pathlib import Path

import pytest

from clickwheel.ipod.ipod_models import ChecksumType
from clickwheel.ipod.itunesdb_writer.mhbd_writer import TrackInfo, write_itunesdb


@pytest.fixture
def backfill(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    from clickwheel.ipod.artworkdb_writer import artwork_writer

    control = tmp_path / "iPod_Control"
    (control / "iTunes").mkdir(parents=True)
    source = tmp_path / "source.mp3"
    source.touch()

    def cover(color):
        data = io.BytesIO()
        image.new("RGB", (8, 8), color).save(data, "PNG")
        monkeypatch.setattr(artwork_writer, "extract_art", lambda _: data.getvalue())

    def track(dbid):
        return TrackInfo(
            title=str(dbid),
            dbid=dbid,
            location=f":iPod_Control:Music:F00:{dbid}.mp3",
            album="Shared",
            artist="Artist",
        )

    old, missing = track(1), track(2)

    def write(tracks, dbid):
        return write_itunesdb(
            str(tmp_path),
            tracks,
            backup=False,
            force_checksum=ChecksumType.NONE,
            pc_file_paths={dbid: str(source)},
        )

    cover("red")
    assert write([old], old.dbid)
    assert old.mhii_link
    cover("blue")
    return control, old, missing, lambda: write([old, missing], missing.dbid)


def test_backfill_preserves_another_tracks_cover(backfill):
    from clickwheel.ipod.artworkdb_writer.artwork_writer import _read_existing_artwork

    control, old, missing, write = backfill
    art = control / "Artwork"

    def pixels(track):
        entries = _read_existing_artwork(str(art / "ArtworkDB"), str(art))
        entry = entries[track.mhii_link]
        assert entry["song_id"] == track.dbid
        assert entry["formats"]
        return entry["formats"]

    original = pixels(old)
    assert write()
    assert pixels(missing) != original
    assert pixels(old) == original


@pytest.mark.parametrize("target", ["iTunesDB", "ArtworkDB"])
def test_failed_backfill_preserves_device_files(backfill, monkeypatch, target):
    control, _, _, write = backfill
    art = control / "Artwork"
    (art / "F9999_1.ithmb").write_bytes(b"stale")
    (art / "other").write_bytes(b"unrelated")

    def snapshot():
        return {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}

    before = snapshot()
    replace = os.replace
    destination = control / ("Artwork" if target == "ArtworkDB" else "iTunes") / target
    failed = False

    def fail_once(src, dst):
        nonlocal failed
        if Path(dst) == destination and not failed:
            failed = True
            raise OSError("simulated device write failure")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    assert not write()
    assert failed
    assert snapshot() == before


def test_rollback_removes_new_thumbnail_and_restores_old_files(tmp_path):
    """Exercise rollback even on installations without the optional image codecs."""
    from clickwheel.ipod.itunesdb_writer.mhbd_writer import _commit_databases

    music = tmp_path / "iTunes"
    music.mkdir()
    art = tmp_path / "Artwork"
    art.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    (music / "iTunesDB").write_bytes(b"old music")
    (art / "ArtworkDB").write_bytes(b"old art")
    (art / "F1055_1.ithmb").write_bytes(b"old pixels")
    for name in ("ArtworkDB", "F1055_1.ithmb", "F1061_1.ithmb"):
        (stage / name).write_bytes(b"new")

    # Missing iTunesDB.tmp forces the final rename to fail after installing art.
    with pytest.raises(FileNotFoundError):
        _commit_databases(
            str(music / "iTunesDB.tmp"), str(music / "iTunesDB"), str(stage)
        )
    assert not list(stage.iterdir())
    assert (music / "iTunesDB").read_bytes() == b"old music"
    assert {p.name: p.read_bytes() for p in art.iterdir()} == {
        "ArtworkDB": b"old art",
        "F1055_1.ithmb": b"old pixels",
    }
