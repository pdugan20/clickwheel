"""Playlist integrity across the CLI, actions, SQLite and MCP wire format."""

from __future__ import annotations

import asyncio
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from clickwheel import actions, cli
from clickwheel.config import Config
from clickwheel.db import Database


@pytest.fixture
def library(tmp_path, sample_track, monkeypatch):
    cfg = Config(music_dir=tmp_path, project_dir=tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)
    with closing(Database(cfg.db_path)) as db:
        for path in ("first", "second", "third"):
            db.upsert_track({**sample_track, "path": path, "title": path})
        db.save_playlist("Mix", ["first", "second"], "keep me")
        yield cfg, db


def paths(db, name="Mix"):
    return [t["path"] for t in db.get_playlist(name)]


def test_unknown_path_cannot_replace_playlist(library):
    _, db = library
    with pytest.raises(actions.PathsNotFoundError) as exc:
        actions.update_playlist(db, "Mix", ["third", "typo"], "lost")
    assert exc.value.unknown_paths == ["typo"]
    assert paths(db) == ["first", "second"]
    assert db.get_playlist_description("Mix") == "keep me"


def test_edit_validates_all_flags_before_changing_membership(library):
    _, db = library
    result = CliRunner().invoke(
        cli.app,
        [
            "edit",
            "Mix",
            "--no-scan",
            "--remove",
            "Artist",
            "--add-track",
            "typo",
            "--description",
            "lost",
        ],
    )
    assert result.exit_code == 1
    assert "typo" in result.output
    assert paths(db) == ["first", "second"]
    assert db.get_playlist_description("Mix") == "keep me"


def test_late_write_failure_rolls_back_edit(library):
    _, db = library
    db.conn.execute("""CREATE TRIGGER reject_description BEFORE UPDATE OF description
        ON playlists BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    result = CliRunner().invoke(
        cli.app,
        [
            "edit",
            "Mix",
            "--no-scan",
            "--remove-track",
            "second",
            "--description",
            "lost",
        ],
    )
    assert result.exit_code != 0
    assert "track(s) removed" not in result.output
    assert paths(db) == ["first", "second"]


def test_create_does_not_replace_racing_writer(library, monkeypatch):
    cfg, db = library
    save = db.save_playlist

    def racing_save(name, *args, **kwargs):
        with closing(Database(cfg.db_path)) as other:
            other.save_playlist(name, ["second"])
        return save(name, *args, **kwargs)

    monkeypatch.setattr(db, "save_playlist", racing_save)
    with pytest.raises(actions.PlaylistAlreadyExistsError):
        actions.create_playlist(db, "Race", ["first"])
    assert paths(db, "Race") == ["second"]


def test_create_replace_and_remove_keep_first_occurrence_order(library):
    _, db = library
    assert actions.create_playlist(db, "New", ["second", "first", "second"]) == 2
    assert paths(db, "New") == ["second", "first"]
    assert actions.update_playlist(db, "New", ["third", "third", "first"]) == (2, True)
    assert paths(db, "New") == ["third", "first"]


def test_empty_playlist_can_be_read_edited_and_deleted(library):
    _, db = library
    db.save_playlist("Empty", [])
    assert actions.get_playlist(db, "Empty") == []
    with pytest.raises(actions.PlaylistNotFoundError):
        actions.get_playlist(db, "Absent")
    runner = CliRunner()
    with patch("questionary.select") as select:
        select.return_value.ask.return_value = "Done"
        assert runner.invoke(cli.app, ["edit", "Empty", "--no-scan"]).exit_code == 0
        select.assert_called_once()
    assert runner.invoke(cli.app, ["delete", "Empty", "--force"]).exit_code == 0
    assert not actions.playlist_exists(db, "Empty")


def test_artist_selection_and_removal_use_the_displayed_group(library, sample_track):
    _, db = library
    db.upsert_track({**sample_track, "path": "guest", "album_artist": "Lead"})
    db.upsert_track({**sample_track, "path": "untagged", "album": None})
    db.upsert_track({**sample_track, "path": "source.flac", "format": "flac"})
    db.save_playlist("Mix", ["first", "guest"])
    assert {a["name"]: a["tracks"] for a in db.get_playlist_artists("Mix")} == {
        "Artist": 1,
        "Lead": 1,
    }
    assert db.remove_artist_from_playlist("Mix", "Artist") == 1
    assert paths(db) == ["guest"]
    expected = {"first", "second", "third", "untagged"}
    assert set(actions.collect_tracks_for_artist(db, "Artist")) == expected
    assert sum(r["tracks"] for r in db.get_albums_by_artist("Artist")) == 4
    assert db.add_artist_to_playlist("Other", "Artist") == 4
    assert set(paths(db, "Other")) == expected


def test_album_selection_includes_null_and_excludes_flac(library, sample_track):
    _, db = library
    db.upsert_track({**sample_track, "path": "untagged", "album": None})
    db.upsert_track({**sample_track, "path": "source.flac", "format": "flac"})
    assert {t["path"] for t in db.get_tracks_by_album("Artist", None)} == {"untagged"}
    assert len(db.get_tracks_by_album("Artist", "Album")) == 3


def test_ipod_artist_drill_down_uses_the_rollup_artist(library, monkeypatch):
    cfg, _ = library
    track = {"artist": "Lead feat. Guest", "album_artist": "Lead"}
    monkeypatch.setattr(actions, "require_ipod", lambda cfg: {})
    monkeypatch.setattr(actions, "read_ipod_track_list", lambda _: [track])
    assert actions.list_ipod_tracks(cfg, artist="Lead") == [track]


@pytest.mark.parametrize(
    ("edit", "value"),
    [
        ("add_tracks_to_playlist", ["third"]),
        ("remove_tracks_from_playlist", ["first"]),
        ("add_artist_to_playlist", "Artist"),
        ("remove_artist_from_playlist", "Artist"),
    ],
)
def test_membership_timestamp_changes_only_on_mutation(library, edit, value):
    _, db = library
    reset = "UPDATE playlists SET updated_at='2001-01-01' WHERE name='Mix'"
    db.conn.execute(reset)
    assert getattr(db, edit)("Mix", value) > 0
    assert db.list_playlists()[0]["updated_at"] != "2001-01-01"
    db.conn.execute(reset)
    assert getattr(db, edit)("Mix", value) == 0
    assert db.list_playlists()[0]["updated_at"] == "2001-01-01"


def test_playlist_list_and_heal_return_real_wire_timestamps(library, monkeypatch):
    mcp = pytest.importorskip("mcp")
    from clickwheel.mcp import _runtime
    from clickwheel.mcp.server import mcp as server

    cfg, db = library
    monkeypatch.setattr(_runtime, "load_config", lambda: cfg)
    db.mark_missing({"first"})

    async def exercise():
        async with mcp.Client(server) as client:
            page = await client.call_tool("list_playlist_tracks", {"name": "Mix"})
            missing = page.structured_content["result"][0]["missing_since"]
            assert isinstance(missing, (float, int))
            result = await client.call_tool("heal_playlist", {"name": "Mix"})
            assert result.structured_content["dropped"] == 1
            assert (
                result.structured_content["dropped_tracks"][0]["missing_since"]
                == missing
            )

    asyncio.run(exercise())
    assert paths(db) == ["second"]


def test_unicode_literal_search_and_apple_candidates(library, sample_track):
    _, db = library
    db.upsert_track(
        {
            **sample_track,
            "path": "match",
            "artist": "Élan",
            "title": "Straße_100%",
            "album": "Été",
        }
    )
    for query in ("e\u0301LAN", "STRASSE", "%", "_"):
        assert [row["path"] for row in actions.search_tracks(db, query)] == ["match"]
    assert db.find_track_by_artist_title("éLAN", "STRASSE_100%", "Été") == "match"
    assert db.fuzzy_find_track("Élan", "Straße_100%", "Été") == ("match", 1.0)
    assert db.fuzzy_find_track("%%%%", "first", "Album", 0.3) == (None, 0.0)


def test_indexed_pages_allow_gaps_without_loading_all_tracks(library, sample_track):
    _, db = library
    names = [f"track{i}" for i in range(512)]
    for path in names:
        db.upsert_track({**sample_track, "path": path})
    db.save_playlist("Long", names)
    db.remove_tracks_from_playlist("Long", names[1::11])
    expected = paths(db, "Long")
    steps = 0

    def tick():
        nonlocal steps
        steps += 100
        return 0

    db.conn.set_progress_handler(tick, 100)
    try:
        read = [
            row["path"]
            for offset in range(0, len(expected), 32)
            for row in actions.list_playlist_tracks(db, "Long", offset=offset, limit=32)
        ]
    finally:
        db.conn.set_progress_handler(None, 0)
    assert read == expected
    assert steps < 150 * len(expected)


@pytest.fixture(params=["plex", "apple"])
def remote(request, library, monkeypatch):
    cfg, db = library
    name = "Imported"
    if request.param == "plex":
        from clickwheel import plex

        monkeypatch.setattr(actions, "_require_plex_config", lambda cfg: None)
        monkeypatch.setattr(actions, "_connect_plex", lambda cfg: object())
        target = SimpleNamespace(summary="", smart=False, leafCount=3)
        monkeypatch.setattr(plex, "find_audio_playlist", lambda *a: target)

        def import_tracks(on_read):
            def read(*args):
                on_read()
                return [{"plex_path": path} for path in ("first", "first", "second")]

            monkeypatch.setattr(plex, "read_playlist_tracks", read)
            return actions.pull_playlist_from_plex(cfg, db, name)
    else:
        from clickwheel import applemusic

        cfg.apple_music_user_token = "fixture"
        monkeypatch.setattr(actions, "_require_apple_music_config", lambda cfg: None)
        monkeypatch.setattr(actions, "_resolve_developer_token", lambda cfg: "fixture")
        item = SimpleNamespace(name=name, playlist_id="123", description="")
        monkeypatch.setattr(applemusic, "list_user_playlists", lambda *a: [item])

        def import_tracks(on_read):
            def read(*args):
                on_read()
                return [
                    {
                        "song_id": path,
                        "kind": "catalog",
                        "artist": "Artist",
                        "album": "Album",
                        "title": path,
                    }
                    for path in ("first", "first", "second")
                ]

            monkeypatch.setattr(applemusic, "read_user_playlist_tracks", read)
            return actions.pull_playlist_from_apple_music(cfg, db, name)

    return import_tracks


def test_import_rechecks_create_only_after_network_read(library, remote):
    cfg, db = library

    def competing_save():
        with closing(Database(cfg.db_path)) as other:
            other.save_playlist("Imported", ["third"])

    with pytest.raises(actions.PlaylistAlreadyExistsError):
        remote(competing_save)
    assert paths(db, "Imported") == ["third"]


def test_remote_duplicates_do_not_inflate_saved_count(library, remote):
    _, db = library
    result = remote(lambda: None)
    assert result.matched == 2
    assert paths(db, "Imported") == ["first", "second"]


def test_deep_page_cost_is_independent_of_offset(library):
    _, db = library
    names = [str(i) for i in range(4096)]
    db.conn.executemany("INSERT INTO tracks(path) VALUES (?)", [(s,) for s in names])
    db.save_playlist("Large", names)

    def read(offset):
        steps = 0

        def tick():
            nonlocal steps
            steps += 100
            return 0

        db.conn.set_progress_handler(tick, 100)
        try:
            page = actions.list_playlist_tracks(db, "Large", offset=offset, limit=32)
            assert [t["path"] for t in page] == names[offset : offset + 32]
        finally:
            db.conn.set_progress_handler(None, 0)
        return steps

    assert read(4000) < 2 * read(0)


def test_legacy_gaps_and_removals_preserve_paging_order(library):
    cfg, db = library
    db.save_playlist("Legacy", ["third", "second", "first"], "description")
    db.conn.execute("UPDATE playlist_tracks SET position = 10 + position * 3")
    db.conn.execute("PRAGMA user_version=0")
    db.commit()
    before = db.list_playlists()
    with closing(Database(cfg.db_path)) as upgraded:
        assert upgraded.list_playlists() == before
        assert (
            actions.list_playlist_tracks(upgraded, "Legacy", offset=1, limit=1)[0][
                "path"
            ]
            == "second"
        )
        assert [
            r[0]
            for r in upgraded.conn.execute(
                "SELECT position FROM playlist_tracks WHERE playlist_id = "
                "(SELECT id FROM playlists WHERE name='Legacy') ORDER BY position"
            )
        ] == [0, 1, 2]
        upgraded.mark_missing({"third"})
        actions.heal_playlist(upgraded, "Legacy")
        assert (
            actions.list_playlist_tracks(upgraded, "Legacy", offset=1, limit=1)[0][
                "path"
            ]
            == "first"
        )
