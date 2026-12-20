"""Cancellation and reported outcomes through the in-memory MCP transport."""

from __future__ import annotations

import asyncio
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import pytest

pytest.importorskip("mcp")

import mcp

from clickwheel import actions, ipod
from clickwheel.config import Config
from clickwheel.db import Database
from clickwheel.ipod import sync
from clickwheel.mcp import _runtime, _sync_state
from clickwheel.mcp.server import mcp as server
from clickwheel.mcp.tools import ipod as tools


@pytest.fixture
def transfer(tmp_path, sample_track, monkeypatch):
    cfg = Config(music_dir=tmp_path, project_dir=tmp_path, ipod_mount=tmp_path / "ipod")
    cfg.ipod_mount.mkdir()
    monkeypatch.setattr(tools, "load_config", lambda: cfg)
    monkeypatch.setattr(_runtime, "load_config", lambda: cfg)
    tracks = []
    with closing(Database(cfg.db_path)) as db:
        for i in range(2):
            src = tmp_path / f"track-{i}.mp3"
            src.write_bytes(b"fixture")
            row = {**sample_track, "path": str(src), "title": src.name, "has_art": 0}
            tracks.append(row)
            db.upsert_track(row)
        db.save_playlist("Mix", [t["path"] for t in tracks])
    remote = {"mhlt": [], "mhlp": []}
    monkeypatch.setattr(actions, "require_ipod", lambda _: remote)
    monkeypatch.setattr(ipod, "read_ipod", lambda _: remote)
    writer = Mock(return_value=True)
    monkeypatch.setattr(sync, "write_ipod_db", writer)
    return cfg, tracks, remote, writer


def test_cancelling_mcp_stops_next_copy_and_cleans_up(transfer, monkeypatch):
    cfg, tracks, _, writer = transfer
    entered, release, finished = Event(), Event(), Event()
    cancelled = Event()
    monkeypatch.setattr(tools, "Event", lambda: cancelled)
    actual = sync.shutil.copy

    def copy(src, dest):
        entered.set()
        assert release.wait(5)
        return actual(src, dest)

    copy_spy = Mock(side_effect=copy)
    monkeypatch.setattr(sync.shutil, "copy", copy_spy)
    original = _sync_state.finish

    def finish():
        original()
        finished.set()

    monkeypatch.setattr(_sync_state, "finish", finish)

    async def exercise():
        async with mcp.Client(server) as client:
            task = asyncio.create_task(
                client.call_tool(
                    "add_tracks_to_ipod", {"paths": [t["path"] for t in tracks]}
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                task.cancel()
                assert await asyncio.to_thread(cancelled.wait, 3)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(finished.wait, 4)
            ping = await client.call_tool("list_playlists", {})
            assert not ping.is_error

    asyncio.run(exercise())
    assert copy_spy.call_count == 1
    writer.assert_not_called()
    assert not list(cfg.ipod_mount.rglob("*.mp3"))
    assert _sync_state.snapshot()["done"]


def test_second_operation_cannot_finish_or_eject_active_transfer(transfer, monkeypatch):
    _, tracks, _, writer = transfer
    entered, release = Event(), Event()
    eject = Mock(return_value={"ejected": True})
    monkeypatch.setattr(actions, "eject_ipod", eject)
    actual = sync.shutil.copy

    def copy(src, dest):
        entered.set()
        assert release.wait(6)
        return actual(src, dest)

    monkeypatch.setattr(sync.shutil, "copy", copy)

    async def exercise():
        async with mcp.Client(server) as client:
            task = asyncio.create_task(
                client.call_tool("add_tracks_to_ipod", {"paths": [tracks[0]["path"]]})
            )
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                before = _sync_state.snapshot()
                assert not before["done"]
                for name, params in (
                    ("add_artist_to_ipod", {"artist": "Absent"}),
                    ("eject_ipod", {}),
                ):
                    other = await asyncio.wait_for(client.call_tool(name, params), 2)
                    assert _sync_state.snapshot() == before
                    assert other.is_error and "progress" in other.content[0].text
            finally:
                release.set()
            result = await task
            assert result.structured_content["added"] == 1

    asyncio.run(exercise())
    writer.assert_called_once()
    eject.assert_not_called()
    assert _sync_state.snapshot()["done"]


def test_failed_copy_and_write_do_not_report_mcp_success(transfer, monkeypatch):
    cfg, tracks, _, writer = transfer
    for path in cfg.music_dir.glob("track-*.mp3"):
        path.unlink()

    async def exercise():
        async with mcp.Client(server) as client:
            for name, params in (
                ("add_tracks_to_ipod", {"paths": [tracks[0]["path"]]}),
                ("add_artist_to_ipod", {"artist": "Artist"}),
                ("sync_playlist_to_ipod", {"playlist": "Mix"}),
            ):
                out = await client.call_tool(name, params)
                data = out.structured_content
                assert data["added"] == 0 and data["failed"] > 0
                assert data["library_updated"] is False
                if "synced" in data:
                    assert not data["synced"]
                assert "failed" in out.content[0].text.lower()
                assert "already on" not in out.content[0].text.lower()
            writer.assert_not_called()
            writer.return_value = False
            (cfg.music_dir / "track-0.mp3").touch()
            (cfg.music_dir / "track-1.mp3").touch()
            out = await client.call_tool("sync_playlist_to_ipod", {"playlist": "Mix"})
            assert not out.structured_content["synced"]
            assert not out.structured_content["library_updated"]
            assert "Synced" not in out.content[0].text

    asyncio.run(exercise())


def test_mcp_failed_removal_never_claims_success(transfer):
    _, tracks, remote, writer = transfer
    writer.return_value = False
    remote["mhlt"] = [
        {**tracks[0], "location": ":iPod_Control:Music:F00/a.mp3", "size": 100}
    ]
    remote["mhlp"] = [{"Title": "Mix", "items": []}]

    async def exercise():
        async with mcp.Client(server) as client:
            for name, params in (
                ("remove_tracks_from_ipod", {"paths": [tracks[0]["path"]]}),
                ("remove_artist_from_ipod", {"artist": "Artist"}),
                ("remove_ipod_playlist", {"name": "Mix"}),
            ):
                out = await client.call_tool(name, params)
                data = out.structured_content
                assert not data["library_updated"]
                assert not data.get("removed_playlist", False)
                assert data.get("removed", 0) == data.get("bytes_freed", 0) == 0
                assert "failed" in out.content[0].text.lower()

    asyncio.run(exercise())
