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


def test_commit_ignores_macos_appledouble_files(tmp_path):
    """macOS writes "._<name>" metadata files next to each file on a FAT iPod."""
    pytest.importorskip("numpy")  # the commit's thumbnail cleanup needs it
    from clickwheel.ipod.itunesdb_writer.mhbd_writer import _commit_databases

    music = tmp_path / "iTunes"
    music.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    (music / "iTunesDB.tmp").write_bytes(b"new music")
    for name in ("ArtworkDB", "F1028_1.ithmb", "._ArtworkDB", "._F1028_1.ithmb"):
        (stage / name).write_bytes(b"new")

    _commit_databases(
        str(music / "iTunesDB.tmp"), str(music / "iTunesDB"), str(stage)
    )
    assert (music / "iTunesDB").read_bytes() == b"new music"
    assert sorted(p.name for p in (tmp_path / "Artwork").iterdir()) == [
        "ArtworkDB",
        "F1028_1.ithmb",
    ]


@pytest.mark.parametrize(
    "failure", ["database", "pixels", "short", "missing", "invalid"]
)
def test_unreadable_art_aborts_before_commit(backfill, monkeypatch, failure):
    import builtins

    control, _, _, write = backfill
    artwork = control / "Artwork"
    database = artwork / "ArtworkDB"
    pixels = next(artwork.glob("*.ithmb"))
    if failure == "short":
        pixels.write_bytes(pixels.read_bytes()[:-1])
    elif failure == "missing":
        database.unlink()
    elif failure == "invalid":
        database.write_bytes(b"not an artwork database")

    def snapshot():
        return {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}

    before = snapshot()
    original_open = builtins.open
    reads = 0

    def broken_read(file, mode="r", *args, **kwargs):
        nonlocal reads
        if mode == "rb" and Path(file) == database:
            reads += 1
            if failure == "database" and reads == 2:
                raise OSError("failed preservation read")
        if mode == "rb" and Path(file) == pixels and failure == "pixels":
            raise OSError("failed thumbnail read")
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", broken_read)
    assert not write()
    assert snapshot() == before


@pytest.mark.parametrize(
    ("model", "sizes"),
    [
        ("xA450", {1028: 100, 1029: 200}),
        ("MA477", {1027: 100, 1031: 42}),
        ("MC297", {1061: 56, 1055: 128, 1060: 320}),
        ("M9282", {}),
    ],
)
def test_model_specific_thumbnails(tmp_path, monkeypatch, model, sizes):
    image = pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    from clickwheel.ipod.artworkdb_writer import artwork_writer

    control = tmp_path / "iPod_Control"
    (control / "iTunes").mkdir(parents=True)
    device = control / "Device"
    device.mkdir()
    sysinfo = device / "SysInfo"
    sysinfo.write_text(f"ModelNumStr: {model}\n")
    source = tmp_path / "track.mp3"
    source.touch()
    data = io.BytesIO()
    image.new("RGB", (10, 10), "red").save(data, "PNG")
    monkeypatch.setattr(artwork_writer, "extract_art", lambda _: data.getvalue())
    track = TrackInfo(title="Song", dbid=1, location=":iPod_Control:Music:F00:1.mp3")
    assert write_itunesdb(
        str(tmp_path),
        [track],
        force_checksum=ChecksumType.NONE,
        pc_file_paths={1: str(source)},
    )
    art = control / "Artwork"
    assert {p.name: p.stat().st_size for p in art.glob("*.ithmb")} == {
        f"F{fmt}_1.ithmb": size * size * 2 for fmt, size in sizes.items()
    }
    assert bool(track.mhii_link) == bool(sizes)
    assert sysinfo.read_text() == f"ModelNumStr: {model}\n"


def test_missing_backfill_source_leaves_library_intact(backfill, monkeypatch):
    from clickwheel.ipod.sync import write_ipod_db

    control, old, missing, _ = backfill
    tracks = [
        {
            "title": t.title,
            "artist": t.artist,
            "album": t.album,
            "dbid": t.dbid,
            "trackID": t.dbid,
            "mhiiLink": t.mhii_link,
            "location": t.location,
        }
        for t in (old, missing)
    ]
    monkeypatch.setattr("clickwheel.ipod.read_ipod", lambda _: {"mhlt": tracks})
    source = {**tracks[1], "path": str(control.parent / "vanished.mp3")}
    before = {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}
    assert not write_ipod_db(control.parent, [], artwork_sources=[source])
    assert before == {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}


def test_backfill_preserves_legacy_song_id_cover(backfill):
    from clickwheel.ipod.artworkdb_writer.artwork_writer import _read_existing_artwork

    control, old, missing, write = backfill
    art = control / "Artwork"
    original = _read_existing_artwork(str(art / "ArtworkDB"), str(art))
    pixels = original[old.mhii_link]["formats"]
    old.mhii_link = 0
    assert write()
    entries = _read_existing_artwork(str(art / "ArtworkDB"), str(art))
    assert entries[old.mhii_link]["formats"] == pixels
    assert entries[missing.mhii_link]["formats"] != pixels


def test_missing_required_signature_aborts_artwork_write(backfill, monkeypatch):
    control, old, missing, _ = backfill
    monkeypatch.setattr("clickwheel.ipod.device_info.get_firewire_id", lambda _: None)
    before = {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}
    assert not write_itunesdb(
        str(control.parent),
        [old, missing],
        force_checksum=ChecksumType.HASH58,
        pc_file_paths={missing.dbid: str(control.parent / "source.mp3")},
    )
    assert before == {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}


def test_backfill_reads_named_thumbnail_file(backfill):
    control, _, _, write = backfill
    art = control / "Artwork"
    db = art / "ArtworkDB"
    thumb = next(art.glob("*.ithmb"))
    second = thumb.name.replace("_1.", "_2.")
    db.write_bytes(
        db.read_bytes().replace(
            thumb.name.encode("utf-16-le"), second.encode("utf-16-le")
        )
    )
    thumb.rename(art / second)
    assert write()


@pytest.mark.parametrize("alternate", [1056, 1068])
def test_preserve_alternate_classic_thumbnail(backfill, alternate):
    import struct

    from clickwheel.ipod.artworkdb_writer.artwork_writer import _read_existing_artwork

    control, old, missing, write = backfill
    art = control / "Artwork"
    db = art / "ArtworkDB"
    original = art / "F1055_1.ithmb"
    pixels = original.read_bytes()
    target = art / f"F{alternate}_1.ithmb"
    data = db.read_bytes().replace(
        struct.pack("<I", 1055), struct.pack("<I", alternate)
    )
    db.write_bytes(
        data.replace(original.name.encode("utf-16-le"), target.name.encode("utf-16-le"))
    )
    original.rename(target)
    assert write()
    entries = _read_existing_artwork(str(db), str(art))
    assert entries[old.mhii_link]["formats"][alternate] == pixels
    assert 1055 in entries[missing.mhii_link]["formats"]


@pytest.mark.parametrize(
    ("filename", "fallback"),
    [("iTunesDB", False), ("iTunesCDB", False), ("iTunesCDB", True)],
)
def test_cover_only_preserves_database_bytes(backfill, monkeypatch, filename, fallback):
    import struct
    import zlib

    from clickwheel.ipod import get_ipod_tracks, read_ipod
    from clickwheel.ipod.itunesdb_writer.mhyp_writer import PlaylistInfo
    from clickwheel.ipod.sync import write_ipod_db

    control, old, missing, _ = backfill
    mount = control.parent
    monkeypatch.setattr(
        "clickwheel.ipod.device_info.itdb_write_filename", lambda _: filename
    )
    old.media_type, old.user_id, old.composer = 8, 42, "Sample"
    missing.album = "Different"
    missing.composer = "Keep me too"
    assert write_itunesdb(
        str(mount),
        [old, missing],
        playlists=[PlaylistInfo(name="Books", track_ids=[2, 1])],
        force_checksum=ChecksumType.NONE,
        backup=False,
    )

    if fallback:
        # Older writes with no model information set only the compression flag.
        path = control / "iTunes" / filename
        data = bytearray(path.read_bytes())
        struct.pack_into("<I", data, 0x0C, 1)
        path.write_bytes(data)

    def payload():
        data = (control / "iTunes" / filename).read_bytes()
        body = data[struct.unpack_from("<I", data, 4)[0] :]
        return zlib.decompress(body) if filename == "iTunesCDB" else body

    def tracks():
        return {t["dbid"]: t for t in get_ipod_tracks(read_ipod(mount))}

    before = payload()
    original = tracks()
    assert original[1]["mediaType"] == 8
    assert original[1]["userID"] == 42
    assert original[1]["Composer"] == "Sample"
    assert not original[2]["mhiiLink"]
    source = {**original[2], "path": str(mount / "source.mp3")}
    assert write_ipod_db(mount, [], artwork_sources=[source])
    updated = tracks()
    assert updated[2]["mhiiLink"] and updated[2]["artworkCount"] == 1
    assert updated[1]["mediaType"] == 8
    assert updated[1]["userID"] == 42
    assert updated[1]["Composer"] == "Sample"
    # Even unknown fields, track IDs and playlist chunks must survive unchanged.
    expected = bytearray(before)
    offset = 0
    for _ in original:
        offset = before.index(b"mhit", offset)
        track = updated[struct.unpack_from("<Q", before, offset + 0x70)[0]]
        struct.pack_into("<H", expected, offset + 0x7C, track["artworkCount"])
        struct.pack_into("<I", expected, offset + 0x80, track["artworkSize"])
        expected[offset + 0xA4] = 1
        struct.pack_into("<I", expected, offset + 0x160, track["mhiiLink"])
        offset += struct.unpack_from("<I", before, offset + 8)[0]
    assert payload() == expected


def test_cover_only_rejects_changed_track_list(backfill):
    control, old, missing, _ = backfill
    # The writer now sees only the old track on disk, unlike the caller's snapshot.
    before = {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}
    assert not write_itunesdb(
        str(control.parent),
        [old, missing],
        force_checksum=ChecksumType.NONE,
        pc_file_paths={missing.dbid: str(control.parent / "source.mp3")},
        require_artwork=True,
    )
    assert before == {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}


@pytest.mark.parametrize("scheme", [3, 99])
def test_cover_only_never_strips_existing_signature(backfill, monkeypatch, scheme):
    import struct

    from clickwheel.ipod.itunesdb_writer import mhbd_writer

    control, old, _, _ = backfill
    database = control / "iTunes" / "iTunesDB"
    data = bytearray(database.read_bytes())
    struct.pack_into("<H", data, 0x30, scheme)
    database.write_bytes(data)
    monkeypatch.setattr(
        mhbd_writer, "detect_checksum_type", lambda _: ChecksumType.UNKNOWN
    )
    monkeypatch.setattr("clickwheel.ipod.device_info.get_firewire_id", lambda _: None)
    before = {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}
    assert not write_itunesdb(
        str(control.parent),
        [old],
        pc_file_paths={old.dbid: str(control.parent / "source.mp3")},
        require_artwork=True,
    )
    assert before == {p: p.read_bytes() for p in control.rglob("*") if p.is_file()}


@pytest.mark.parametrize("short_database", [False, True])
def test_cover_only_handles_legacy_track_header(backfill, short_database):
    import struct

    from clickwheel.ipod.itunesdb_writer.mhbd_writer import _patch_track_artwork

    control, old, _, _ = backfill
    data = bytearray((control / "iTunes" / "iTunesDB").read_bytes())
    track = data.index(b"mhit")
    length = struct.unpack_from("<I", data, track + 4)[0]
    del data[track + 0x9C : track + length]
    struct.pack_into("<I", data, track + 4, 0x9C)
    for chunk in (0, data.index(b"mhsd"), track):
        total = struct.unpack_from("<I", data, chunk + 8)[0]
        struct.pack_into("<I", data, chunk + 8, total - length + 0x9C)
    if short_database:
        del data[0x68 : data.index(b"mhsd")]
        struct.pack_into("<II", data, 4, 0x68, len(data))
        struct.pack_into("<I", data, 0x10, 0x13)
        track = data.index(b"mhit")
    old.artwork_size = 300
    updated = _patch_track_artwork(bytes(data), [old])
    assert struct.unpack_from("<I", updated, track + 0x80)[0] == 300
    assert updated[track + 0x9C :] == data[track + 0x9C :]

    from clickwheel.ipod import parse_itunesdb

    assert parse_itunesdb(io.BytesIO(updated))["mhlt"][0]["artworkBySongID"]


def test_cover_only_rejects_lost_image_mapping(backfill):
    from clickwheel.ipod.itunesdb_writer.mhbd_writer import _patch_track_artwork

    control, old, _, _ = backfill
    old.mhii_link = 0
    with pytest.raises(ValueError, match="artwork link"):
        _patch_track_artwork((control / "iTunes" / "iTunesDB").read_bytes(), [old])
