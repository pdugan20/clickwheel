"""Tests for cloud artwork: MusicBrainz lookup, Cover Art Archive fetch,
the mutagen embed helper, and the apply_cloud_artwork orchestration."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

from clickwheel import actions, artwork
from clickwheel.config import Config
from clickwheel.db import Database
from clickwheel.library import write_album_metadata

# A 1x1 JPEG and the PNG magic — enough to exercise the embed paths.
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300"
    "0806060706050807070709090a0c140d0c0b0b0c1912130f14"
    "1d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c303134"
    "34341f27393d38323c2e333432ffc0000b080001000101011100"
    "ffc4001f0000010501010101010100000000000000000102030"
    "405060708090a0bffda0008010100003f00d2cf20ffd9"
)


# ---------------------------------------------------------------------------
# artwork.lookup_release_group
# ---------------------------------------------------------------------------


def _mb_payload(score: int) -> bytes:
    return json.dumps(
        {
            "release-groups": [
                {
                    "id": "9365d16b-1c5a-3b7c-8d2e-aaaaaaaaaaaa",
                    "title": "Frankenchrist",
                    "first-release-date": "1985-10-01",
                    "score": score,
                }
            ]
        }
    ).encode()


def test_lookup_release_group_good_match(monkeypatch):
    monkeypatch.setattr(artwork, "_get", lambda url, timeout: _mb_payload(100))
    match = artwork.lookup_release_group("Dead Kennedys", "Frankenchrist")
    assert match is not None
    assert match.mbid == "9365d16b-1c5a-3b7c-8d2e-aaaaaaaaaaaa"
    assert match.year == 1985


def test_lookup_release_group_low_score_rejected(monkeypatch):
    monkeypatch.setattr(artwork, "_get", lambda url, timeout: _mb_payload(50))
    assert artwork.lookup_release_group("Some", "Album") is None


def test_lookup_release_group_no_results(monkeypatch):
    monkeypatch.setattr(artwork, "_get", lambda url, timeout: b'{"release-groups": []}')
    assert artwork.lookup_release_group("Nobody", "Nothing") is None


def test_lookup_release_group_network_error(monkeypatch):
    def boom(url, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(artwork, "_get", boom)
    try:
        artwork.lookup_release_group("X", "Y")
        raise AssertionError("expected ArtworkLookupError")
    except artwork.ArtworkLookupError:
        pass


# ---------------------------------------------------------------------------
# artwork.fetch_front_cover
# ---------------------------------------------------------------------------


def test_fetch_front_cover_returns_bytes(monkeypatch):
    monkeypatch.setattr(artwork, "_get", lambda url, timeout: _TINY_JPEG)
    assert artwork.fetch_front_cover("some-mbid") == _TINY_JPEG


def test_fetch_front_cover_404_returns_none(monkeypatch):
    def not_found(url, timeout):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(artwork, "_get", not_found)
    assert artwork.fetch_front_cover("no-art-mbid") is None


# ---------------------------------------------------------------------------
# artwork._get — transient-failure retry
# ---------------------------------------------------------------------------


class _FakeResp:
    """Minimal stand-in for the object urllib.request.urlopen returns."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def test_get_retries_transient_failure_then_succeeds(monkeypatch):
    """A connection error is retried; a later success is still returned."""
    calls: list[int] = []

    def flaky(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError("connection reset")
        return _FakeResp(b"ok")

    monkeypatch.setattr("urllib.request.urlopen", flaky)
    monkeypatch.setattr("clickwheel.artwork.time.sleep", lambda _s: None)

    assert artwork._get("https://example/x", timeout=5) == b"ok"
    assert len(calls) == 3


def test_get_does_not_retry_404(monkeypatch):
    """A 4xx is a definitive answer — raised at once, never retried."""
    calls: list[int] = []

    def not_found(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError("https://example/x", 404, "Not Found", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", not_found)
    monkeypatch.setattr("clickwheel.artwork.time.sleep", lambda _s: None)

    try:
        artwork._get("https://example/x", timeout=5)
        raise AssertionError("expected HTTPError")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
    assert len(calls) == 1


def test_get_retries_5xx_then_raises_after_exhaustion(monkeypatch):
    """A 5xx is retried, then surfaced once the attempt budget is spent."""
    calls: list[int] = []

    def server_error(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError("https://example/x", 503, "Down", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", server_error)
    monkeypatch.setattr("clickwheel.artwork.time.sleep", lambda _s: None)

    try:
        artwork._get("https://example/x", timeout=5)
        raise AssertionError("expected HTTPError")
    except urllib.error.HTTPError as exc:
        assert exc.code == 503
    assert len(calls) == artwork._MAX_ATTEMPTS


# ---------------------------------------------------------------------------
# library.write_album_metadata
# ---------------------------------------------------------------------------


def test_write_album_metadata_mp3(tmp_path):
    from mutagen.id3 import ID3

    f = tmp_path / "track.mp3"
    f.write_bytes(b"")
    art_done, year_done = write_album_metadata(f, art=_TINY_JPEG, year=1985)
    assert art_done and year_done

    tags = ID3(str(f))
    assert any(k.startswith("APIC") for k in tags)
    assert str(tags["TDRC"].text[0]) == "1985"


def test_write_album_metadata_skips_existing_art(tmp_path):
    f = tmp_path / "track.mp3"
    f.write_bytes(b"")
    write_album_metadata(f, art=_TINY_JPEG, year=1985)
    # Second pass: art already present, so it must not re-embed.
    art_done, year_done = write_album_metadata(f, art=_TINY_JPEG, year=1990)
    assert art_done is False
    assert year_done is True


def _jpeg_header(width: int, height: int) -> bytes:
    """Just enough of a JPEG for its size to be read: the start-of-image
    marker, a JFIF APP0 segment, and a baseline start-of-frame header."""
    app0 = b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00" + bytes(9)
    sof0 = (
        b"\xff\xc0"
        + (11).to_bytes(2, "big")
        + b"\x08"  # sample precision
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + b"\x01\x01\x11\x00"  # one component
    )
    return b"\xff\xd8" + app0 + sof0


def _empty_flac(path: Path) -> None:
    """Write a minimal valid FLAC: the stream marker plus a STREAMINFO block
    (44.1 kHz, stereo, 16-bit, no audio frames)."""
    streaminfo = (
        (4096).to_bytes(2, "big")  # min block size
        + (4096).to_bytes(2, "big")  # max block size
        + bytes(6)  # min/max frame size (unknown)
        + ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big")
        + bytes(16)  # MD5 of audio data
    )
    header = bytes([0x80]) + len(streaminfo).to_bytes(3, "big")  # last block
    path.write_bytes(b"fLaC" + header + streaminfo)


def test_write_album_metadata_flac(tmp_path):
    from mutagen.flac import FLAC

    f = tmp_path / "track.flac"
    _empty_flac(f)
    art_done, year_done = write_album_metadata(f, art=_jpeg_header(3, 2), year=1985)
    assert art_done and year_done

    flac = FLAC(str(f))
    assert len(flac.pictures) == 1
    assert flac.pictures[0].type == 3
    assert flac.pictures[0].mime == "image/jpeg"
    assert (flac.pictures[0].width, flac.pictures[0].height) == (3, 2)
    assert flac["date"] == ["1985"]


def test_write_album_metadata_flac_skips_existing_art(tmp_path):
    from mutagen.flac import FLAC

    f = tmp_path / "track.flac"
    _empty_flac(f)
    write_album_metadata(f, art=_TINY_JPEG, year=1985)
    art_done, year_done = write_album_metadata(f, art=_TINY_JPEG, year=1990)
    assert art_done is False
    assert year_done is True
    assert len(FLAC(str(f)).pictures) == 1


def test_image_dimensions_skips_jpeg_fill_bytes():
    """JPEG allows extra 0xFF fill bytes before a marker."""
    from clickwheel.library import _image_dimensions

    header = _jpeg_header(3, 2)
    padded = header[:2] + b"\xff\xff" + header[2:]
    assert _image_dimensions(padded) == {"width": 3, "height": 2}


def test_write_album_metadata_skips_unknown_format(tmp_path):
    f = tmp_path / "track.wav"
    f.write_bytes(b"")
    assert write_album_metadata(f, art=_TINY_JPEG, year=1985) == (False, False)


# ---------------------------------------------------------------------------
# actions.apply_cloud_artwork
# ---------------------------------------------------------------------------


def test_apply_cloud_artwork_orchestration(tmp_path, tmp_db: Database, monkeypatch):
    """Two album folders: one matches MusicBrainz, one doesn't."""
    matched = tmp_path / "Matched Album"
    unmatched = tmp_path / "Unmatched Album"
    matched.mkdir()
    unmatched.mkdir()
    matched_tracks = [matched / "01.mp3", matched / "02.mp3"]
    unmatched_tracks = [unmatched / "01.mp3"]
    for p in [*matched_tracks, *unmatched_tracks]:
        p.write_bytes(b"")

    monkeypatch.setattr(
        "clickwheel.library.find_audio_files",
        lambda target: matched_tracks + unmatched_tracks,
    )

    def fake_scan(path):
        folder = Path(path).parent.name
        return {"artist": "Artist", "album_artist": "Artist", "album": folder}

    monkeypatch.setattr("clickwheel.actions.scan_file", fake_scan)
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)

    def fake_lookup(artist, album, **_kw):
        if album == "Matched Album":
            return artwork.AlbumMatch(mbid="mbid-1", title=album, year=1985)
        return None

    monkeypatch.setattr("clickwheel.artwork.lookup_release_group", fake_lookup)
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover", lambda mbid, **_kw: _TINY_JPEG
    )

    embedded: list[str] = []

    def fake_write(path, *, art, year):
        embedded.append(str(path))
        return (art is not None, year is not None)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", fake_write)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.albums_seen == 2
    assert result.albums_matched == 1
    assert result.art_embedded == 2  # two tracks in the matched album
    assert result.years_set == 2
    assert result.unmatched == ["Artist — Unmatched Album"]
    assert result.art_fetch_failed == []
    # Both outcomes — positive and negative — should be cached now.
    assert tmp_db.get_mb_match("Artist", "Matched Album")["status"] == "matched"
    assert tmp_db.get_mb_match("Artist", "Unmatched Album")["status"] == "unmatched"


def test_apply_cloud_artwork_records_fetch_failure(
    tmp_path, tmp_db: Database, monkeypatch
):
    """An album that matches MusicBrainz but whose art fetch fails lands in
    art_fetch_failed — distinct from a genuine no-art result — and its
    release year is still written."""
    album = tmp_path / "Matched Album"
    album.mkdir()
    tracks = [album / "01.mp3", album / "02.mp3"]
    for p in tracks:
        p.write_bytes(b"")

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: tracks)
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)

    def fake_scan(path):
        return {"artist": "Artist", "album_artist": "Artist", "album": "Matched Album"}

    monkeypatch.setattr("clickwheel.actions.scan_file", fake_scan)

    def fake_lookup(artist, album, **_kw):
        return artwork.AlbumMatch(mbid="mbid-1", title=album, year=1985)

    monkeypatch.setattr("clickwheel.artwork.lookup_release_group", fake_lookup)

    def boom(mbid, **_kw):
        raise artwork.ArtworkLookupError("Cover Art Archive error: HTTP 503")

    monkeypatch.setattr("clickwheel.artwork.fetch_front_cover", boom)

    def fake_write(path, *, art, year):
        return (art is not None, year is not None)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", fake_write)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.albums_matched == 1
    assert result.art_embedded == 0
    assert result.years_set == 2  # year still written despite the art failure
    assert result.art_fetch_failed == ["Artist — Matched Album"]
    assert result.unmatched == []
    # MB match still gets cached even when the art fetch failed.
    assert tmp_db.get_mb_match("Artist", "Matched Album")["status"] == "matched"


def test_apply_cloud_artwork_survives_vanished_file(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A track indexed by an earlier scan but gone from disk by the time
    we try to write to it must not abort the whole pass — the other
    files in the same album still get their tags written."""
    album = tmp_path / "Matched Album"
    album.mkdir()
    vanished = album / "01.mp3"
    real = album / "02.mp3"
    for p in (vanished, real):
        p.write_bytes(b"")

    monkeypatch.setattr(
        "clickwheel.library.find_audio_files", lambda target: [vanished, real]
    )
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": "Matched Album",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "clickwheel.artwork.lookup_release_group",
        lambda artist, album, **_kw: artwork.AlbumMatch(
            mbid="mbid-1", title=album, year=1990
        ),
    )
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover", lambda mbid, **_kw: _TINY_JPEG
    )

    def fake_write(path, *, art, year):
        if path == vanished:
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return (art is not None, year is not None)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", fake_write)

    # Must not raise; result reflects only the surviving file.
    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.albums_matched == 1
    assert result.art_embedded == 1
    assert result.years_set == 1
    assert result.write_failed == [str(vanished)]


def test_apply_cloud_artwork_survives_unwritable_file(
    tmp_path, tmp_db: Database, monkeypatch
):
    """mutagen wraps write failures (e.g. a read-only file) in MutagenError,
    which isn't an OSError. One such file must be recorded and skipped, not
    abort the pass."""
    from mutagen import MutagenError

    album = tmp_path / "Matched Album"
    album.mkdir()
    locked = album / "01.mp3"
    real = album / "02.mp3"
    for p in (locked, real):
        p.write_bytes(b"")

    monkeypatch.setattr(
        "clickwheel.library.find_audio_files", lambda target: [locked, real]
    )
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": "Matched Album",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "clickwheel.artwork.lookup_release_group",
        lambda artist, album, **_kw: artwork.AlbumMatch(
            mbid="mbid-1", title=album, year=1990
        ),
    )
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover", lambda mbid, **_kw: _TINY_JPEG
    )

    def fake_write(path, *, art, year):
        if path == locked:
            raise MutagenError(PermissionError(13, "Permission denied", str(path)))
        return (art is not None, year is not None)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", fake_write)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.albums_matched == 1
    assert result.art_embedded == 1
    assert result.years_set == 1
    assert result.write_failed == [str(locked)]


def test_apply_cloud_artwork_uses_mb_cache(tmp_path, tmp_db: Database, monkeypatch):
    """A cached match is reused without hitting MusicBrainz."""
    album = tmp_path / "Cached Album"
    album.mkdir()
    track = album / "01.mp3"
    track.write_bytes(b"")

    tmp_db.save_mb_match("Artist", "Cached Album", mbid="mb-cached", year=1999)

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: [track])
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": "Cached Album",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)

    network_calls: list[tuple[str, str]] = []

    def boom(artist, album, **_kw):
        network_calls.append((artist, album))
        raise AssertionError("MB should not be queried on a cache hit")

    monkeypatch.setattr("clickwheel.artwork.lookup_release_group", boom)
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover", lambda mbid, **_kw: _TINY_JPEG
    )
    monkeypatch.setattr(
        "clickwheel.library.write_album_metadata",
        lambda path, *, art, year: (art is not None, year is not None),
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert network_calls == []
    assert result.cache_hits == 1
    assert result.cache_misses == 0
    assert result.albums_matched == 1
    assert result.years_set == 1


def test_apply_cloud_artwork_negative_cache(tmp_path, tmp_db: Database, monkeypatch):
    """A cached `unmatched` row blocks re-querying MB for known no-matches."""
    album = tmp_path / "Obscure Album"
    album.mkdir()
    track = album / "01.mp3"
    track.write_bytes(b"")

    tmp_db.save_mb_match("Obscure Artist", "Obscure Album", mbid=None, year=None)

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: [track])
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Obscure Artist",
            "album_artist": "Obscure Artist",
            "album": "Obscure Album",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)

    def boom(artist, album, **_kw):
        raise AssertionError("MB should not be queried on a cached unmatched")

    monkeypatch.setattr("clickwheel.artwork.lookup_release_group", boom)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.cache_hits == 1
    assert result.cache_misses == 0
    assert result.unmatched == ["Obscure Artist — Obscure Album"]
    assert result.albums_matched == 0


def test_apply_cloud_artwork_per_album_skip(tmp_path, tmp_db: Database, monkeypatch):
    """If every track already has art + year per the index, no MB call
    happens and the album is recorded as skipped-complete."""
    from tests.test_repair_albumartist import _track_row

    album = tmp_path / "Complete Album"
    album.mkdir()
    track = album / "01.mp3"
    track.write_bytes(b"")
    row = _track_row(
        track, artist="Artist", album="Complete Album", albumartist="Artist"
    )
    row["has_art"] = 1
    row["year"] = 2005
    tmp_db.upsert_track(row)
    tmp_db.commit()

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: [track])
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": "Complete Album",
        },
    )

    def boom(*_a, **_kw):
        raise AssertionError("Complete albums shouldn't trigger MB or art fetch")

    monkeypatch.setattr("clickwheel.artwork.lookup_release_group", boom)
    monkeypatch.setattr("clickwheel.artwork.fetch_front_cover", boom)
    monkeypatch.setattr(
        "clickwheel.library.write_album_metadata", lambda *_a, **_kw: (False, False)
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path)

    assert result.albums_skipped_complete == 1
    assert result.cache_hits == 0
    assert result.cache_misses == 0
    assert result.albums_matched == 0


def test_apply_cloud_artwork_refresh_bypasses_cache(
    tmp_path, tmp_db: Database, monkeypatch
):
    """`refresh=True` ignores the cache and re-queries MB."""
    album = tmp_path / "Stale Album"
    album.mkdir()
    track = album / "01.mp3"
    track.write_bytes(b"")

    # Wrong year in the cache — the refresh should overwrite it.
    tmp_db.save_mb_match("Artist", "Stale Album", mbid="mb-old", year=1900)

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: [track])
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": "Stale Album",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)

    monkeypatch.setattr(
        "clickwheel.artwork.lookup_release_group",
        lambda artist, album, **_kw: artwork.AlbumMatch(
            mbid="mb-fresh", title=album, year=2024
        ),
    )
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover", lambda mbid, **_kw: _TINY_JPEG
    )
    monkeypatch.setattr(
        "clickwheel.library.write_album_metadata",
        lambda path, *, art, year: (art is not None, year is not None),
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, refresh=True)

    assert result.cache_misses == 1
    assert result.cache_hits == 0
    cached = tmp_db.get_mb_match("Artist", "Stale Album")
    assert cached["mbid"] == "mb-fresh"
    assert cached["year"] == 2024


# ---------------------------------------------------------------------------
# apply_cloud_artwork: Plex fallback
# ---------------------------------------------------------------------------

_PLEX_ART = b"plex-cover"


def _plex_cfg(tmp_path: Path, *, enabled: bool = True) -> Config:
    return Config(
        music_dir=tmp_path,
        project_dir=tmp_path,
        plex_enabled=enabled,
        plex_url="http://example.invalid:32400",
        plex_token="t",
        plex_library_name="Music",
    )


def _plex_fallback_setup(
    tmp_path,
    monkeypatch,
    mb_matches,
    plex_lookup,
    *,
    files_have_art=False,
    album_names=None,
):
    """One single-track album folder per key of `mb_matches`, whose value is
    the MusicBrainz result for it (mbid "no-cover" has no Cover Art Archive
    image). `plex_lookup` maps a Plex path to the (art, year) Plex has for
    it; an exception as the art makes the cover download raise it. Pass
    files_have_art=True to make the writer report existing art, and
    album_names to tag folders with a different album name than their own.

    Returns (writes, connects, lookups): what each album was written with,
    the Plex connection attempts, and the folders looked up in Plex."""
    album_names = album_names or {}
    tracks = []
    for album in mb_matches:
        (tmp_path / album).mkdir()
        (tmp_path / album / "01.mp3").write_bytes(b"")
        tracks.append(tmp_path / album / "01.mp3")

    monkeypatch.setattr("clickwheel.library.find_audio_files", lambda target: tracks)
    monkeypatch.setattr(
        "clickwheel.actions.scan_file",
        lambda path: {
            "artist": "Artist",
            "album_artist": "Artist",
            "album": album_names.get(Path(path).parent.name, Path(path).parent.name),
            "title": "Song",
        },
    )
    monkeypatch.setattr("clickwheel.actions.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "clickwheel.artwork.lookup_release_group",
        lambda artist, album, **_kw: mb_matches.get(album),
    )
    monkeypatch.setattr(
        "clickwheel.artwork.fetch_front_cover",
        lambda mbid, **_kw: None if mbid == "no-cover" else _TINY_JPEG,
    )

    connects: list[object] = []
    lookups: list[str] = []

    def fake_connect(cfg):
        connects.append(cfg)
        return object()

    def recording_find(section, plex_path, title):
        lookups.append(Path(plex_path).parent.name)
        art, year = plex_lookup(plex_path)
        return SimpleNamespace(art=art, year=year)

    def fake_download(album):
        if isinstance(album.art, Exception):
            raise album.art
        return album.art

    monkeypatch.setattr("clickwheel.actions._connect_plex", fake_connect)
    monkeypatch.setattr("clickwheel.plex.find_music_section", lambda s, n: object())
    monkeypatch.setattr("clickwheel.plex.find_album_for_file", recording_find)
    monkeypatch.setattr("clickwheel.plex.album_year", lambda album: album.year)
    monkeypatch.setattr("clickwheel.plex.download_album_art", fake_download)

    writes: dict[str, tuple[bytes | None, int | None]] = {}

    def fake_write(path, *, art, year):
        writes[Path(path).parent.name] = (art, year)
        return (art is not None and not files_have_art, year is not None)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", fake_write)
    return writes, connects, lookups


def test_apply_cloud_artwork_plex_fills_what_musicbrainz_lacks(
    tmp_path, tmp_db: Database, monkeypatch
):
    """Plex supplies art and year for an unmatched album, only the year for
    a match without one, and isn't asked about a complete match."""
    writes, connects, lookups = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {
            "Complete": artwork.AlbumMatch(mbid="mbid-1", title="Complete", year=1990),
            "No Match": None,
            "No Year": artwork.AlbumMatch(mbid="mbid-2", title="No Year", year=None),
        },
        lambda plex_path: (_PLEX_ART, 1977),
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert writes == {
        "Complete": (_TINY_JPEG, 1990),
        "No Match": (_PLEX_ART, 1977),
        "No Year": (_TINY_JPEG, 1977),
    }
    assert lookups == ["No Match", "No Year"]
    assert len(connects) == 1  # connected once, reused
    assert result.plex_filled == ["Artist — No Match", "Artist — No Year"]
    assert result.unmatched == ["Artist — No Match"]
    assert result.plex_error is None


def test_apply_cloud_artwork_plex_art_not_counted_when_files_have_art(
    tmp_path, tmp_db: Database, monkeypatch
):
    """MusicBrainz has the year but no cover; Plex's cover is offered but the
    file already has art, so nothing from Plex is written."""
    writes, _, _ = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"No Cover": artwork.AlbumMatch(mbid="no-cover", title="No Cover", year=1990)},
        lambda plex_path: (_PLEX_ART, 1977),
        files_have_art=True,
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert writes == {"No Cover": (_PLEX_ART, 1990)}
    assert result.plex_filled == []


def test_apply_cloud_artwork_plex_connection_error_disables_fallback(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A Plex connection failure is reported once and stops further Plex
    attempts; the run itself carries on."""
    writes, _, lookups = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"A": None, "B": None},
        lambda plex_path: (_PLEX_ART, 1977),
    )
    attempts: list[object] = []

    def failing_connect(cfg):
        attempts.append(cfg)
        raise actions.PlexUnreachableError("Couldn't reach Plex")

    monkeypatch.setattr("clickwheel.actions._connect_plex", failing_connect)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert len(attempts) == 1
    assert result.plex_error == "Couldn't reach Plex"
    assert lookups == []
    assert writes == {}
    assert result.unmatched == ["Artist — A", "Artist — B"]


def test_apply_cloud_artwork_plex_album_error_keeps_going(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A Plex error for one album is recorded and the next album is still
    looked up."""

    def lookup(plex_path):
        if Path(plex_path).parent.name == "A":
            raise RuntimeError("boom")
        return (_PLEX_ART, 1977)

    writes, _, lookups = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None, "B": None}, lookup
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert lookups == ["A", "B"]
    assert result.plex_failed == ["A: boom"]
    assert result.plex_error is None
    assert writes == {"B": (_PLEX_ART, 1977)}
    assert result.plex_filled == ["Artist — B"]


def test_apply_cloud_artwork_plex_disabled_never_connects(
    tmp_path, tmp_db: Database, monkeypatch
):
    writes, connects, _ = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None}, lambda plex_path: (_PLEX_ART, 1977)
    )

    result = actions.apply_cloud_artwork(
        tmp_db, tmp_path, cfg=_plex_cfg(tmp_path, enabled=False)
    )

    assert connects == []
    assert writes == {}
    assert result.plex_filled == []


def test_apply_cloud_artwork_plex_lookup_runs_once_per_album(
    tmp_path, tmp_db: Database, monkeypatch
):
    """An album Plex was already asked about isn't looked up again on the
    next run, whether or not Plex had anything. `refresh=True` (from
    `fix --refresh-mb`) looks it up again."""
    _, _, lookups = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"Has Data": None, "Nothing": None},
        lambda plex_path: (
            (_PLEX_ART, 1977) if "Has Data" in plex_path else (None, None)
        ),
    )
    cfg = _plex_cfg(tmp_path)

    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert lookups == ["Has Data", "Nothing"]

    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert lookups == ["Has Data", "Nothing"]

    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg, refresh=True)
    assert lookups == ["Has Data", "Nothing", "Has Data", "Nothing"]


def test_apply_cloud_artwork_plex_looks_up_each_disc_folder(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A two-disc album in two folders gets Plex data for both folders."""
    writes, _, lookups = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"CD1": None, "CD2": None},
        lambda plex_path: (_PLEX_ART, 1977),
        album_names={"CD1": "Two Disc", "CD2": "Two Disc"},
    )

    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert lookups == ["CD1", "CD2"]
    assert writes == {"CD1": (_PLEX_ART, 1977), "CD2": (_PLEX_ART, 1977)}


def test_apply_cloud_artwork_plex_retries_after_failed_write(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A folder whose write failed isn't recorded as looked up, so the next
    run fetches Plex's data and writes it again."""
    _, _, lookups = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None}, lambda plex_path: (_PLEX_ART, 1977)
    )
    attempts: list[str] = []

    def write_fails_once(path, *, art, year):
        attempts.append(Path(path).parent.name)
        if len(attempts) == 1:
            raise PermissionError(13, "Permission denied", str(path))
        return (True, True)

    monkeypatch.setattr("clickwheel.library.write_album_metadata", write_fails_once)
    cfg = _plex_cfg(tmp_path)

    first = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    second = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)

    assert len(first.write_failed) == 1
    assert lookups == ["A", "A"]
    assert second.plex_filled == ["Artist — A"]


def test_apply_cloud_artwork_plex_keeps_year_when_cover_download_fails(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A failed cover download still lets Plex's year through, and the
    folder is looked up again next run."""
    writes, _, lookups = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"A": None},
        lambda plex_path: (OSError("cover timed out"), 1977),
    )
    cfg = _plex_cfg(tmp_path)

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)

    assert writes == {"A": (None, 1977)}
    assert result.plex_failed == ["A: cover timed out"]
    assert lookups == ["A", "A"]


def test_apply_cloud_artwork_plex_fetches_only_what_is_missing(
    tmp_path, tmp_db: Database, monkeypatch
):
    """MusicBrainz has the cover but no year: Plex supplies the year and
    its cover isn't downloaded."""
    writes, _, _ = _plex_fallback_setup(
        tmp_path,
        monkeypatch,
        {"No Year": artwork.AlbumMatch(mbid="mbid-1", title="No Year", year=None)},
        lambda plex_path: (_PLEX_ART, 1977),
    )
    downloads: list[object] = []
    monkeypatch.setattr(
        "clickwheel.plex.download_album_art",
        lambda album: downloads.append(album) or _PLEX_ART,
    )

    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert writes == {"No Year": (_TINY_JPEG, 1977)}
    assert downloads == []


def test_apply_cloud_artwork_plex_looks_up_again_when_folder_gains_tracks(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A folder recorded as looked up gets a new Plex lookup once a track is
    added, and none while its tracks are unchanged."""
    _, _, lookups = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None}, lambda plex_path: (_PLEX_ART, 1977)
    )
    cfg = _plex_cfg(tmp_path)
    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert lookups == ["A"]

    added = tmp_path / "A" / "02.mp3"
    added.write_bytes(b"")
    monkeypatch.setattr(
        "clickwheel.library.find_audio_files",
        lambda target: [tmp_path / "A" / "01.mp3", added],
    )
    actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)

    assert lookups == ["A", "A"]


def test_plex_retries_same_path_replacement_but_skips_its_own_writes(
    tmp_path, tmp_db: Database, monkeypatch
):
    _, _, lookups = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None}, lambda plex_path: (_PLEX_ART, 1977)
    )
    cfg = _plex_cfg(tmp_path)
    track = tmp_path / "A" / "01.mp3"

    def embed(path, *, art, year):
        path.write_bytes(art)
        return True, True

    monkeypatch.setattr("clickwheel.library.write_album_metadata", embed)
    for original in (b"", b"replacement without artwork"):
        track.write_bytes(original)
        actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
        assert track.read_bytes() == _PLEX_ART
        actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert lookups == ["A", "A"]


def test_apply_cloud_artwork_plex_truncated_cover_keeps_going(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A cover response cut off mid-download (http.client.IncompleteRead,
    which isn't an OSError) is recorded for that album, and later albums
    are still processed."""
    from http.client import IncompleteRead

    def lookup(plex_path):
        if Path(plex_path).parent.name == "A":
            return (IncompleteRead(b"partial", 10), 1977)
        return (_PLEX_ART, 1980)

    writes, _, _ = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None, "B": None}, lookup
    )

    result = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=_plex_cfg(tmp_path))

    assert writes == {"A": (None, 1977), "B": (_PLEX_ART, 1980)}
    assert len(result.plex_failed) == 1
    assert result.plex_failed[0].startswith("A: ")


def test_apply_cloud_artwork_plex_errors_are_retried(
    tmp_path, tmp_db: Database, monkeypatch
):
    """A Plex error for an album isn't recorded, so the next run asks
    again."""
    failures = ["boom"]

    def lookup(plex_path):
        if failures:
            raise RuntimeError(failures.pop())
        return (_PLEX_ART, 1977)

    writes, _, lookups = _plex_fallback_setup(
        tmp_path, monkeypatch, {"A": None}, lookup
    )
    cfg = _plex_cfg(tmp_path)

    first = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert first.plex_failed == ["A: boom"]

    second = actions.apply_cloud_artwork(tmp_db, tmp_path, cfg=cfg)
    assert lookups == ["A", "A"]
    assert writes == {"A": (_PLEX_ART, 1977)}
    assert second.plex_filled == ["Artist — A"]
