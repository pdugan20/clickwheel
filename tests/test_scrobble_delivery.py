"""Last.fm submission tests use a local SQLite cache and a stub client."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from unittest.mock import Mock

import pylast
import pytest
from typer.testing import CliRunner

from clickwheel import actions, cli, scrobble
from clickwheel.config import Config
from clickwheel.db import Database


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    cfg = Config(
        music_dir=tmp_path,
        project_dir=tmp_path,
        ipod_mount=tmp_path,
        lastfm_api_key="fixture",
        lastfm_api_secret="fixture",
        lastfm_session_key="fixture",
    )
    play = scrobble.PendingScrobble(
        "Artist", "Title", "Album", int(time.time()) - 60, 60
    )
    network = Mock()
    monkeypatch.setattr(pylast, "LastFMNetwork", lambda **kw: network)
    monkeypatch.setattr(actions, "require_ipod", lambda cfg: {})
    monkeypatch.setattr(scrobble, "read_ipod_plays", lambda mount: [])
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)
    with closing(Database(cfg.db_path)) as db:
        yield cfg, db, play, network.scrobble_many


def test_cache_rolls_back_on_real_failure_and_only_skips_duplicates(delivery):
    _, db, play, _ = delivery
    other = scrobble.PendingScrobble("B", "Bad", None, 100, 15)
    db.conn.execute("""CREATE TRIGGER fail_cache BEFORE INSERT ON scrobble_cache
        WHEN NEW.title = 'Bad' BEGIN SELECT RAISE(ABORT,'full'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="full"):
        scrobble.cache_scrobbles(db.conn, [play, other])
    assert scrobble.get_pending_scrobbles(db.conn) == []
    assert scrobble.cache_scrobbles(db.conn, [play, play]) == 1


def test_read_only_cache_prevents_send_and_reports_error(delivery, monkeypatch):
    cfg, db, play, send = delivery
    monkeypatch.setattr(scrobble, "read_ipod_plays", lambda mount: [play])
    db.conn.execute("PRAGMA query_only=ON")
    with pytest.raises(actions.ClickwheelError, match="cache"):
        actions.collect_ipod_plays(cfg, db)
    db.conn.execute("PRAGMA query_only=OFF")
    scrobble.cache_scrobbles(db.conn, [play])
    db.conn.execute("PRAGMA query_only=ON")
    with pytest.raises(actions.ClickwheelError, match="cache"):
        actions.submit_pending_scrobbles(cfg, db)
    send.assert_not_called()
    assert len(scrobble.get_pending_scrobbles(db.conn)) == 1


def test_accepted_batch_with_local_ack_failure_is_not_replayed(delivery):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    snapshot = actions.read_pending_scrobbles(db)
    send.side_effect = lambda data: db.conn.execute("PRAGMA query_only=ON")
    result = actions.submit_pending_scrobbles(cfg, db)
    db.conn.execute("PRAGMA query_only=OFF")
    assert result.submitted == 1 and result.failed == 0
    assert result.unconfirmed == 1
    assert actions.read_pending_scrobbles(db) == []
    send.side_effect = None
    with closing(Database(cfg.db_path)) as other:
        retry = actions.submit_pending_scrobbles(cfg, other, pending=snapshot)
        assert retry.submitted == 0 and retry.unconfirmed == 1
    send.assert_called_once()
    status = CliRunner().invoke(cli.app, ["scrobble"])
    assert status.exit_code == 1 and "unconfirmed" in status.output.lower()
    send.assert_called_once()


def test_transient_ack_error_retries_sql_only(delivery):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    calls = []

    def fail_first():
        calls.append(1)
        return len(calls) == 1

    db.conn.create_function("fail_first", 0, fail_first)
    db.conn.execute("""
        CREATE TRIGGER first_ack BEFORE UPDATE OF submitted ON scrobble_cache
        WHEN NEW.submitted=1 AND fail_first() BEGIN SELECT RAISE(ABORT,'busy'); END""")
    result = actions.submit_pending_scrobbles(cfg, db)
    assert result.submitted == 1 and result.failed == result.remaining_pending == 0
    assert len(calls) == 2
    send.assert_called_once()


def test_two_submitters_cannot_send_same_snapshot(delivery):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    snapshot = actions.read_pending_scrobbles(db)
    seen = []

    def overlapping_send(data):
        seen.append(data)
        if len(seen) == 1:
            with closing(Database(cfg.db_path)) as other:
                actions.submit_pending_scrobbles(cfg, other, pending=snapshot)

    send.side_effect = overlapping_send
    assert actions.submit_pending_scrobbles(cfg, db).submitted == 1
    assert len(seen) == 1
    assert actions.read_pending_scrobbles(db) == []


def test_failed_batch_can_retry_and_cli_drains_without_new_plays(delivery):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    send.side_effect = [OSError("offline"), None]
    result = actions.submit_pending_scrobbles(cfg, db)
    assert result.failed == result.remaining_pending == 1
    dry = CliRunner().invoke(cli.app, ["scrobble", "--dry-run"])
    assert dry.exit_code == 0 and "Title" in dry.output
    send.assert_called_once()
    result = CliRunner().invoke(cli.app, ["scrobble"])
    assert result.exit_code == 0, result.output
    assert send.call_count == 2
    assert actions.read_pending_scrobbles(db) == []


@pytest.mark.parametrize(
    ("responses", "answer", "exit_code"),
    [
        ([OSError("offline"), OSError("offline")], "y", 1),
        ([OSError("offline")], "n", 1),
        ([OSError("offline"), None], "y", 0),
    ],
)
def test_cli_status_tracks_final_submission_outcome(
    delivery, monkeypatch, responses, answer, exit_code
):
    _, db, play, send = delivery
    monkeypatch.setattr(scrobble, "read_ipod_plays", lambda mount: [play])
    send.side_effect = responses
    result = CliRunner().invoke(cli.app, ["scrobble"], input=answer + "\n")
    assert result.exit_code == exit_code, result.output
    assert send.call_count == len(responses)
    assert len(actions.read_pending_scrobbles(db)) == exit_code


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("waiting for response"),
        pylast.NetworkError(None, TimeoutError("waiting for response")),
        pylast.WSError(None, 504, "gateway timeout"),
        pylast.WSError(None, 502, "bad gateway"),
    ],
)
def test_ambiguous_network_timeout_is_held_across_calls(delivery, failure):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    send.side_effect = failure
    result = actions.submit_pending_scrobbles(cfg, db)
    assert result.unconfirmed == 1 and result.remaining_pending == 0
    assert actions.submit_pending_scrobbles(cfg, db).unconfirmed == 1
    send.assert_called_once()


def test_definitive_session_rejection_can_retry_after_reauthorization(delivery):
    cfg, db, play, send = delivery
    scrobble.cache_scrobbles(db.conn, [play])
    send.side_effect = [pylast.WSError(None, 9, "invalid session"), None]
    failure = actions.submit_pending_scrobbles(cfg, db)
    assert failure.failed == failure.remaining_pending == 1
    assert not failure.submitted and not failure.unconfirmed
    cfg.lastfm_session_key = "renewed"
    retry = actions.submit_pending_scrobbles(cfg, db)
    assert retry.submitted == 1 and retry.remaining_pending == 0
    assert send.call_count == 2


def test_mcp_reports_unconfirmed_in_dry_run_and_submission(delivery, monkeypatch):
    pytest.importorskip("mcp")
    from clickwheel.mcp import _runtime
    from clickwheel.mcp.tools import scrobble as tools

    cfg, db, play, send = delivery
    monkeypatch.setattr(_runtime, "load_config", lambda: cfg)
    scrobble.cache_scrobbles(db.conn, [play])
    send.side_effect = TimeoutError()
    for dry_run in (False, True, False):
        result = tools.submit_scrobbles(dry_run=dry_run)
        assert result.structured_content["unconfirmed"] == 1
        assert "unconfirmed" in result.content[0].text.lower()
    assert "unconfirmed" in tools.get_pending_scrobbles().content[0].text.lower()
    send.assert_called_once()


def test_migrates_legacy_pending_without_resending_completed_plays(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.execute("""CREATE TABLE scrobble_cache (id INTEGER PRIMARY KEY, artist TEXT,
            album TEXT, title TEXT, timestamp INTEGER, duration_seconds REAL,
            submitted INTEGER DEFAULT 0, submitted_at TIMESTAMP,
            UNIQUE(artist,title,timestamp))""")
        old.execute("""INSERT INTO scrobble_cache(artist,title,timestamp,submitted)
            VALUES ('A','Done',1,1), ('B','Pending',2,0)""")
        old.commit()
    with closing(Database(path)) as db:
        assert [p["title"] for p in actions.read_pending_scrobbles(db)] == ["Pending"]
        assert actions.unconfirmed_scrobbles(db) == 0


def test_rejected_batch_retries_only_its_plays(delivery):
    cfg, db, play, send = delivery
    plays = [
        scrobble.PendingScrobble(
            play.artist, f"Title {n}", None, play.timestamp - n, 60
        )
        for n in range(51)
    ]
    scrobble.cache_scrobbles(db.conn, plays)
    send.side_effect = [None, pylast.WSError(None, 11, "Service offline"), None]
    result = actions.submit_pending_scrobbles(cfg, db)
    assert result.submitted == 50
    assert result.failed == result.remaining_pending == 1
    assert result.unconfirmed == 0
    retry = actions.submit_pending_scrobbles(cfg, db)
    assert retry.submitted == 1 and retry.remaining_pending == 0
    assert [len(call.args[0]) for call in send.call_args_list] == [50, 1, 1]
    assert send.call_args_list[1] == send.call_args_list[2]


def test_cache_failure_reaches_both_adapters(delivery, monkeypatch):
    cfg, db, play, send = delivery
    monkeypatch.setattr(scrobble, "read_ipod_plays", lambda mount: [play])
    db.conn.execute("""CREATE TRIGGER full BEFORE INSERT ON scrobble_cache
        BEGIN SELECT RAISE(ABORT,'out of space'); END""")
    result = CliRunner().invoke(cli.app, ["scrobble"])
    assert result.exit_code == 1 and "cache" in result.output
    pytest.importorskip("mcp")
    from mcp.server.mcpserver.exceptions import ToolError

    from clickwheel.mcp import _runtime
    from clickwheel.mcp.tools import scrobble as tools

    monkeypatch.setattr(_runtime, "load_config", lambda: cfg)
    with pytest.raises(ToolError, match="cache"):
        tools.submit_scrobbles()
    send.assert_not_called()


def test_failed_upgrade_rolls_back_all_new_columns_before_retry(tmp_path, monkeypatch):
    path = tmp_path / "upgrade.db"
    connect = sqlite3.connect
    with closing(connect(path)) as old:
        old.executescript("""
            CREATE TABLE scrobble_cache (id INTEGER PRIMARY KEY, artist TEXT,
                album TEXT, title TEXT, timestamp INTEGER, duration_seconds REAL,
                submitted INTEGER DEFAULT 0, submitted_at TIMESTAMP,
                UNIQUE(artist,title,timestamp));
            INSERT INTO scrobble_cache(artist, title, timestamp)
                VALUES ('Artist','Pending',10);
            CREATE TABLE transcodes(source_path TEXT PRIMARY KEY, source_mtime REAL,
                output_path TEXT, bitrate INTEGER, converted_at TIMESTAMP);
            INSERT INTO transcodes VALUES ('song.flac', 1, 'song.mp3', 320, NULL);
        """)

    class InterruptedUpgrade(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "ADD COLUMN output_size" in sql:
                raise sqlite3.OperationalError("interrupted migration")
            return super().execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3, "connect", lambda name: connect(name, factory=InterruptedUpgrade)
        )
        with pytest.raises(sqlite3.OperationalError, match="interrupted migration"):
            Database(path)
    with closing(connect(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "submission_started_at" not in {
            r[1] for r in raw.execute("PRAGMA table_info(scrobble_cache)")
        }
        assert "output_mtime_ns" not in {
            r[1] for r in raw.execute("PRAGMA table_info(transcodes)")
        }
    with closing(Database(path)) as db:
        assert actions.read_pending_scrobbles(db)[0]["title"] == "Pending"
        assert db.get_transcode("song.flac")["bitrate"] == 320
