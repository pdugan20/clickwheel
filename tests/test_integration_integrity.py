"""Exercise remote adapters without contacting live services."""

from __future__ import annotations

import asyncio
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from clickwheel import actions, applemusic, cli, config, plex
from clickwheel.db import Database


@pytest.fixture
def library(tmp_path, sample_track, monkeypatch):
    cfg = config.Config(
        music_dir=tmp_path,
        project_dir=tmp_path,
        apple_music_enabled=True,
        apple_music_user_token="fixture",
        apple_music_developer_token="fixture",
        apple_music_team_id="fixture",
        plex_enabled=True,
        plex_url="fixture",
        plex_token="fixture",
    )
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)
    monkeypatch.setattr(applemusic, "detect_icloud_music_library", lambda *a: False)
    monkeypatch.setattr(actions, "_connect_plex", lambda _: object())
    with closing(Database(cfg.db_path)) as db:
        db.upsert_track({**sample_track, "path": "one.mp3"})
        db.upsert_track({**sample_track, "path": "two.mp3", "title": "Another Song"})
        db.save_playlist("Mix", ["one.mp3"])
        yield cfg, db


def test_zero_match_refresh_never_sends_stale_apple_id(library, monkeypatch):
    _, db = library
    db.upsert_apple_music_song("one.mp3", "stale", "catalog", 1.0, "us")
    match = Mock(return_value=None)
    push = Mock(return_value={"data": [{"id": "fake"}]})
    monkeypatch.setattr(applemusic, "match_track", match)
    monkeypatch.setattr(applemusic, "create_library_playlist", push)
    out = CliRunner().invoke(
        cli.app, ["apple", "push", "Mix", "--refresh"], input="y\n"
    )
    assert out.exit_code == 1 and "No tracks" in out.output
    push.assert_not_called()
    match.assert_called_once()
    assert db.get_apple_music_song("one.mp3") is None


def test_confirmed_apple_push_uses_only_previewed_song_ids(library, monkeypatch):
    _, db = library
    db.upsert_apple_music_song("one.mp3", "approved", "catalog", 1.0, "us")
    push = Mock(return_value={"data": [{"id": "fake"}]})
    monkeypatch.setattr(applemusic, "create_library_playlist", push)

    def confirm(*args, **kwargs):
        db.upsert_apple_music_song("one.mp3", "later", "catalog", 1.0, "us")
        return True

    monkeypatch.setattr(cli.typer, "confirm", confirm)
    result = CliRunner().invoke(cli.app, ["apple", "push", "Mix"])
    assert result.exit_code == 0, result.output
    assert push.call_args.args[-1] == [{"id": "approved", "type": "songs"}]


@pytest.mark.parametrize(
    "field", ["artist", "album", "title", "disc_number", "track_number"]
)
def test_changed_identity_invalidates_song_mapping_only_when_needed(library, field):
    _, db = library
    db.upsert_apple_music_song("one.mp3", "old", "catalog", 1.0, "us")
    db.upsert_track({"path": "one.mp3", "genre": "Other"})
    assert db.get_apple_music_song("one.mp3")["song_id"] == "old"
    db.upsert_track({"path": "one.mp3", field: None})
    assert db.get_apple_music_song("one.mp3") is None


def test_pull_skips_missing_and_orphaned_tracks(library, monkeypatch):
    cfg, db = library
    db.mark_missing({"one.mp3"})
    db.upsert_apple_music_song("one.mp3", "miss", "catalog", 1.0, "us")
    db.upsert_apple_music_song("gone.mp3", "gone", "catalog", 1.0, "us")
    assert db.get_track_path_by_apple_song_id("miss", "us") is None
    assert db.get_track_path_by_apple_song_id("gone") is None
    assert db.find_track_by_artist_title("Artist", "Track", "Album") is None
    assert db.fuzzy_find_track("Artist", "Track", "Album") == (None, 0.0)
    playlist = SimpleNamespace(
        name="Stop",
        playlist_id="x",
        description="",
        summary="",
        smart=False,
        leafCount=2,
    )
    monkeypatch.setattr(applemusic, "list_user_playlists", lambda *a: [playlist])
    monkeypatch.setattr(
        applemusic,
        "read_user_playlist_tracks",
        lambda *a: [
            {
                "song_id": song,
                "kind": "catalog",
                "title": "Track",
                "artist": "Artist",
                "album": "Album",
            }
            for song in ("miss", "gone")
        ],
    )
    apple = actions.pull_playlist_from_apple_music(cfg, db, "Stop")
    assert apple.matched == len(db.get_playlist("Stop")) == 0
    monkeypatch.setattr(plex, "find_audio_playlist", lambda *a: playlist)
    monkeypatch.setattr(
        plex,
        "read_playlist_tracks",
        lambda *a: [{"plex_path": "one.mp3"}, {"plex_path": "two.mp3"}],
    )
    pulled = actions.pull_playlist_from_plex(cfg, db, "Plex")
    assert pulled.matched == len(db.get_playlist("Plex")) == 1
    assert db.get_missing_tracks_in_playlist("Plex") == []


def test_reverse_song_lookup_uses_index_and_scales(library):
    _, db = library

    def measure(count):
        for n in range(count):
            path = f"{n}.mp3"
            db.upsert_track({"path": path, "title": f"track{n}"})
            db.upsert_apple_music_song(path, str(n), "catalog", 1.0, "us")
        queries = []
        db.conn.set_trace_callback(queries.append)
        steps = 0

        def tick():
            nonlocal steps
            steps += 100
            return 0

        db.conn.set_progress_handler(tick, 100)
        try:
            for n in range(count):
                assert db.get_track_path_by_apple_song_id(str(n), "us") == f"{n}.mp3"
        finally:
            db.conn.set_progress_handler(None, 0)
            db.conn.set_trace_callback(None)
        plan = db.conn.execute("EXPLAIN QUERY PLAN " + queries[-1]).fetchall()
        assert not any("SCAN " in r["detail"] for r in plan)
        return steps

    small = measure(128)
    assert measure(512) < 6 * small


def test_plex_exports_are_distinct_bounded_and_stable(library, monkeypatch):
    cfg, db = library
    upload = Mock(return_value=SimpleNamespace(leafCount=1))
    monkeypatch.setattr(plex, "find_music_section", lambda *a: object())
    monkeypatch.setattr(plex, "upload_playlist", upload)
    filenames = []
    for name, track in (
        ("My Mix", "one.mp3"),
        ("My_Mix", "two.mp3"),
        ("my_mix", "one.mp3"),
        ("演" * 260, "two.mp3"),
    ):
        db.save_playlist(name, [track])
        path = Path(actions.sync_playlist_to_plex(cfg, db, name).m3u_local_path)
        assert upload.call_args.args[2] == name
        assert path.exists() and len(os.fsencode(path.name)) <= 255
        assert path.name.casefold() not in filenames
        filenames.append(path.name.casefold())
        assert actions.sync_playlist_to_plex(cfg, db, name).m3u_local_path == str(path)
    assert "one.mp3" in Path(upload.call_args_list[0].args[-1]).read_text()


def test_config_precedence_is_recomputed_without_environment_writes(
    tmp_path, monkeypatch
):
    yaml = tmp_path / "config.yaml"
    env = tmp_path / ".env"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", yaml)
    monkeypatch.delenv("MUSIC_DIR", raising=False)
    monkeypatch.delenv("IPOD_CAPACITY_GB", raising=False)
    yaml.write_text("music_dir: /config\nipod_capacity_gb: 60\n")
    env.write_text("MUSIC_DIR=/dotenv\n")
    assert config.load_config().music_dir == Path("/dotenv")
    assert "MUSIC_DIR" not in os.environ and "IPOD_CAPACITY_GB" not in os.environ
    monkeypatch.setenv("MUSIC_DIR", "/env")
    assert config.load_config().music_dir == Path("/env")
    monkeypatch.delenv("MUSIC_DIR")
    env.write_text("MUSIC_DIR=/changed\n")
    assert config.load_config().music_dir == Path("/changed")
    env.unlink()
    assert config.load_config().music_dir == Path("/config")


def test_disabled_integrations_return_schema_valid_mcp_lists(tmp_path, monkeypatch):
    mcp = pytest.importorskip("mcp")
    from clickwheel.mcp import _runtime
    from clickwheel.mcp.server import mcp as server

    cfg = config.Config(music_dir=tmp_path, project_dir=tmp_path)
    monkeypatch.setattr(_runtime, "load_config", lambda: cfg)

    async def exercise():
        async with mcp.Client(server) as client:
            for kind in ("plex", "apple_music"):
                result = await client.call_tool(f"list_{kind}_playlists", {})
                assert not result.is_error
                assert result.structured_content["error"] == f"{kind}_not_configured"
                assert result.structured_content["playlists"] == []
                assert "disabled" in result.structured_content["message"].lower()

    asyncio.run(exercise())
