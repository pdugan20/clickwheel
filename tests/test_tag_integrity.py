"""Metadata cleanup must only fill the intended track's missing fields."""

from unittest.mock import Mock

import pytest
from mutagen.easyid3 import EasyID3

from clickwheel import actions, artwork, library
from tests.test_artwork import _jpeg_header
from tests.test_cloud_genres import _make_mp3, _patch_network


@pytest.fixture
def lookups(monkeypatch):
    network = _patch_network(monkeypatch, {"A": ["Rock"], "B": ["Jazz"]})
    years = {"A": 2010, "B": 1982}
    monkeypatch.setattr(
        artwork,
        "lookup_release_group",
        lambda artist, album: artwork.AlbumMatch(album, album, years[album]),
    )
    covers = Mock(side_effect=lambda album: _jpeg_header(years[album], 2))
    monkeypatch.setattr(artwork, "fetch_front_cover", covers)
    return network, covers


def test_distinct_albums_in_one_folder(mock_config, tmp_db, lookups):
    folder = mock_config.music_dir
    for name in ["A", "B"]:
        _make_mp3(folder / f"{name}.mp3", album=name)
    actions.scan_library(mock_config, tmp_db)
    actions.apply_cloud_artwork(tmp_db, folder)
    actions.apply_cloud_genres(tmp_db, folder, api_key="fixture")
    b = library.scan_file(folder / "B.mp3")
    assert (b["year"], b["art_width"], b["genre"]) == (1982, 1982, "Jazz")


def test_self_titled_guest_credit(mock_config, tmp_db):
    folder = mock_config.music_dir
    for artist in ("Band", "Band feat. Guest"):
        _make_mp3(
            folder / f"{artist}.mp3", artist=artist, album="Band", albumartist="Band"
        )
    actions.scan_library(mock_config, tmp_db)
    result = actions.repair_albumartist(tmp_db, folder)
    assert result.repaired == 0
    assert EasyID3(folder / "Band feat. Guest.mp3")["albumartist"] == ["Band"]


def test_fill_art_keeps_precise_date(mock_config, tmp_db, lookups):
    track = mock_config.music_dir / "song.mp3"
    _make_mp3(track, album="A")
    tags = EasyID3(track)
    tags["date"] = "2010-07-23"
    tags.save()
    actions.scan_library(mock_config, tmp_db)
    actions.apply_cloud_artwork(tmp_db, mock_config.music_dir)
    assert EasyID3(track)["date"] == ["2010-07-23"]


def test_cleanup_updates_index_and_avoids_repeat_fetch(mock_config, tmp_db, lookups):
    folder = mock_config.music_dir
    track = folder / "song.mp3"
    _make_mp3(track, album="A", albumartist="A")
    actions.scan_library(mock_config, tmp_db)
    tmp_db.save_playlist("Mix", [str(track)])
    for _ in range(2):
        actions.repair_albumartist(tmp_db, folder)
        actions.apply_cloud_artwork(tmp_db, folder)
        actions.apply_cloud_genres(tmp_db, folder, api_key="fixture")
    _, covers = lookups
    assert covers.call_count == 1
    row = tmp_db.get_playlist("Mix")[0]
    assert (row["album_artist"], row["year"], row["has_art"], row["genre"]) == (
        "Artist",
        2010,
        1,
        "Rock",
    )
    assert row["mtime"] == track.stat().st_mtime


@pytest.mark.parametrize("provider", ["art", "genre"])
def test_outage_is_not_cached(mock_config, tmp_db, lookups, monkeypatch, provider):
    folder = mock_config.music_dir
    _make_mp3(folder / "song.mp3", album="A")
    actions.scan_library(mock_config, tmp_db)
    network, _ = lookups
    with monkeypatch.context() as p:
        if provider == "art":
            p.setattr(
                artwork,
                "lookup_release_group",
                Mock(side_effect=artwork.ArtworkLookupError()),
            )
            actions.apply_cloud_artwork(tmp_db, folder)
            assert tmp_db.get_mb_match("Artist", "A") is None
        else:
            p.setattr(network, "get_album", Mock(side_effect=OSError()))
            actions.apply_cloud_genres(tmp_db, folder, api_key="fixture")
            assert tmp_db.get_genre_match("Artist", "A") is None
    assert actions.apply_cloud_artwork(tmp_db, folder).art_embedded == 1
    assert (
        actions.apply_cloud_genres(tmp_db, folder, api_key="fixture").tracks_tagged == 1
    )
