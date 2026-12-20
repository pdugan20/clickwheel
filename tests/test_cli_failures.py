"""Automation must see incomplete operations even if some work succeeded."""

from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from clickwheel import actions, cli, transcode
from tests.test_cloud_genres import _make_mp3, _patch_network


@pytest.fixture
def run_cli(mock_config, monkeypatch):
    mock_config.auto_scan = False
    mock_config.lastfm_api_key = "fixture"
    monkeypatch.setattr(cli, "load_config", lambda: mock_config)
    monkeypatch.setattr(cli, "_check_macos", lambda: None)

    def run(*args):
        result = CliRunner().invoke(cli.app, list(args))
        if result.exception and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    return run


@pytest.mark.parametrize("converted", [[], ["ok.mp3"]])
def test_conversion_reports_incomplete_batch(run_cli, monkeypatch, converted):
    monkeypatch.setattr(transcode, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(actions, "resolve_flac_sources", lambda *a, **kw: [{}])
    result = actions.ConvertResult(
        converted=converted, failed=[{"path": "missing.flac", "reason": "offline"}]
    )
    monkeypatch.setattr(actions, "convert_tracks", lambda *a, **kw: result)
    out = run_cli("convert", "--no-scan", "--all-flac")
    assert out.exit_code == 1 and "missing.flac" in out.output
    assert ("clickwheel select" in out.output) == bool(converted)


@pytest.mark.parametrize(
    "partial", [actions.PlexUnreachableError("offline"), actions.PlexSyncResult(2, 1)]
)
def test_plex_reports_partial_batch_and_finishes_all_targets(
    run_cli, monkeypatch, partial
):
    monkeypatch.setattr(
        actions, "list_playlists", lambda db: [{"name": "A"}, {"name": "B"}]
    )
    sync = Mock(side_effect=[partial, actions.PlexSyncResult(2, 2)])
    monkeypatch.setattr(actions, "sync_playlist_to_plex", sync)
    out = run_cli("sync-plex", "--all", "--no-scan")
    assert sync.call_count == 2 and "2/2" in out.output
    assert out.exit_code == 1


@pytest.mark.parametrize(
    ("phase", "problem"),
    [
        ("repair_albumartist", {"failed": ["a"]}),
        ("apply_cloud_artwork", {"lookup_failed": ["a"]}),
        ("apply_cloud_artwork", {"art_fetch_failed": ["a"]}),
        ("apply_cloud_artwork", {"write_failed": ["a"]}),
        ("apply_cloud_artwork", {"plex_error": "offline"}),
        ("apply_cloud_artwork", {"plex_failed": ["a"]}),
        ("apply_cloud_genres", {"lookup_failed": ["a"]}),
        ("apply_cloud_genres", {"write_failed": ["a"]}),
        ("repair_albumartist", OSError("offline")),
        ("apply_cloud_artwork", OSError("offline")),
        ("apply_cloud_genres", OSError("offline")),
        ("apply_cloud_artwork", {"unmatched": ["a"]}),
        ("apply_cloud_genres", {"unmatched": ["a"]}),
        ("apply_cloud_genres", {"skipped_no_credentials": True}),
    ],
)
def test_fix_finishes_and_distinguishes_errors_from_no_match(
    run_cli, monkeypatch, phase, problem
):
    steps = {
        "repair_albumartist": actions.AlbumArtistRepairResult(),
        "apply_cloud_artwork": actions.ArtworkResult(),
        "apply_cloud_genres": actions.GenreResult(),
    }
    for name, value in steps.items():
        fn = Mock(return_value=value)
        if name == phase:
            if isinstance(problem, Exception):
                fn.side_effect = problem
            else:
                for key, setting in problem.items():
                    setattr(value, key, setting)
        monkeypatch.setattr(actions, name, fn)
    out = run_cli("fix")
    actions.apply_cloud_genres.assert_called_once()
    ok = isinstance(problem, dict) and (
        "unmatched" in problem or "skipped_no_credentials" in problem
    )
    assert out.exit_code == (0 if ok else 1), out.output
    assert ("cleanup complete" in out.output) == ok


def test_unwritable_genre_continues_and_reports_failed_path(
    mock_config, tmp_db, monkeypatch
):
    import mutagen

    folder = mock_config.music_dir
    for name in ("a", "b"):
        _make_mp3(folder / f"{name}.mp3")
    _patch_network(monkeypatch, {"Album": ["Jazz"]})
    actions.scan_library(mock_config, tmp_db)
    original = mutagen.File

    def fail_one(path, **kwargs):
        audio = original(path, **kwargs)
        if str(path).endswith("a.mp3"):
            audio.save = Mock(side_effect=OSError("read only"))
        return audio

    monkeypatch.setattr(mutagen, "File", fail_one)
    result = actions.apply_cloud_genres(tmp_db, folder, api_key="fixture")
    assert result.tracks_tagged == 1
    assert result.write_failed == [str(folder / "a.mp3")]


def test_scan_reports_read_errors_without_claiming_success(run_cli, monkeypatch):
    monkeypatch.setattr(
        actions, "scan_library", lambda *a, **kw: actions.ScanResult(errors=1)
    )
    out = run_cli("scan")
    assert out.exit_code == 1 and "couldn't be read" in out.output
    assert "up to date" not in out.output


def test_unreachable_profile_is_a_failure(run_cli, monkeypatch):
    monkeypatch.setattr("clickwheel.scrobble.get_lastfm_profile", lambda *a: None)
    cfg = cli.load_config()
    cfg.lastfm_api_secret = "fixture"
    out = run_cli("scrobble", "--status")
    assert out.exit_code == 1 and "reach" in out.output
